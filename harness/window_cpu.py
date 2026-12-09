"""Bound the serving process's CPU share during the generator's native measurement window."""

from math import ceil, isfinite
from typing import NamedTuple


class CpuReading(NamedTuple):
    started_ns: int
    finished_ns: int
    cpu_seconds: float
    ticks_per_second: int


def clock_drift_ns(elapsed_ns):
    """Allow up to 1,000 ppm of relative rate error between the two monotonic clocks."""
    return (elapsed_ns + 999) // 1000


class ClockBounds(NamedTuple):
    before: int
    after: int
    lower: int
    upper: int


def exchange_bounds(exchange, boundary, require_exchanges):
    if not isinstance(exchange, dict):
        return None
    bounds = exchange.get("target_minus_controller_monotonic_bounds_ns")
    if (
        not isinstance(bounds, list)
        or len(bounds) != 2
        or not all(type(ns) is int for ns in bounds)
        or bounds[0] > bounds[1]
    ):
        return None
    if "controller_before" not in exchange and "controller_after" not in exchange:
        return None if require_exchanges else ClockBounds(boundary, boundary, *bounds)
    if not all(
        isinstance(exchange.get(k), dict) for k in ("controller_before", "controller_after")
    ):
        return None
    before = exchange.get("controller_before", {}).get("monotonic_ns")
    after = exchange.get("controller_after", {}).get("monotonic_ns")
    remote = exchange.get("target_monotonic_ns")
    remote_after = exchange.get("target_monotonic_after_ns")
    if (
        not all(type(t) is int for t in (before, after, remote, remote_after))
        or before > after
        or remote_after < remote
        or bounds != [remote_after - after, remote - before]
    ):
        return None
    return ClockBounds(before, after, *bounds)


def target_interval(native, invocation, seconds, *, require_exchanges=False):
    start, cutoff = native.get("start_ns"), native.get("cutoff_ns")
    invoked = invocation.get("start", {}).get("monotonic_ns")
    exited = invocation.get("end", {}).get("monotonic_ns")
    if not all(type(ns) is int for ns in (invoked, start, cutoff, exited)):
        return None
    if not invoked <= start < cutoff <= exited or cutoff - start != seconds * 10**9:
        return None
    phases = invocation.get("target_roundtrips", {})
    if not isinstance(phases, dict):
        return None
    first = exchange_bounds(phases.get("start", {}), invoked, require_exchanges)
    last = exchange_bounds(phases.get("end", {}), exited, require_exchanges)
    if not first or not last or first.after > invoked or last.before < exited:
        return None
    budget = clock_drift_ns(last.after - first.before)
    if first.lower > last.upper + budget or last.lower > first.upper + budget:
        return None
    # Intersect the expanded offset bounds from both exchanges at each boundary.
    inner_start = start + min(
        first.upper + clock_drift_ns(start - first.before),
        last.upper + clock_drift_ns(last.after - start),
    )
    inner_end = cutoff + max(
        first.lower - clock_drift_ns(cutoff - first.before),
        last.lower - clock_drift_ns(last.after - cutoff),
    )
    return (inner_start, inner_end) if inner_start < inner_end else None


def cpu_reading(point):
    cpu = point["process"].get("cpu_seconds")
    hz = point.get("clock_ticks_per_second")
    if (
        type(cpu) not in (float, int)
        or not isfinite(cpu)
        or cpu < 0
        or type(hz) is not int
        or hz <= 0
    ):
        return None
    return CpuReading(
        point["clock"]["monotonic_ns"], point["sample_finished_monotonic_ns"], cpu, hz
    )


def valid_cpu_span(first, last, width):
    elapsed = (last.finished_ns - first.started_ns) / 1e9
    # A cgroup quota can be used across every allowed CPU during a short interval.
    # User and system time are independent integer counters.
    return (
        first.ticks_per_second == last.ticks_per_second
        and first.finished_ns < last.started_ns
        and first.cpu_seconds <= last.cpu_seconds
        and (
            width is None
            or last.cpu_seconds <= first.cpu_seconds + width * elapsed + 2 / first.ticks_per_second
        )
    )


def physical_cpu_series(readings, width, *, bound_adjacent=True):
    return (
        len(readings) >= 2
        and all(reading is not None for reading in readings)
        and valid_cpu_span(readings[0], readings[-1], width)
        and all(
            valid_cpu_span(a, b, width if bound_adjacent else None)
            for a, b in zip(readings, readings[1:])
        )
    )


def interior_readings(timeline, interval, strict):
    readings = []
    for point in timeline:
        if point.get("phase") != "measurement-start":
            continue
        start = point["clock"].get("monotonic_ns")
        finish = point.get("sample_finished_monotonic_ns")
        if (
            type(start) is int
            and type(finish) is int
            and interval[0] <= start <= finish < interval[1]
        ):
            reading = cpu_reading(point)
            if reading is None and strict:
                return []
            if reading is not None:
                readings.append(reading)
    return readings


def measured_cpu_share(
    native, invocation, timeline, target, seconds, *, strict=True, require_exchanges=False
):
    capacity = target.get("cpu_capacity")
    cpus = target.get("cpu_ids")
    if not isinstance(cpus, list) or not all(type(cpu) is int and cpu >= 0 for cpu in cpus):
        return None
    width = len(set(cpus))
    if (
        type(capacity) not in (float, int)
        or not isfinite(capacity)
        or not 0 < capacity <= width
        or type(seconds) not in (int, float)
        or not isfinite(seconds)
        or seconds <= 0
    ):
        return None
    interval = target_interval(native, invocation, seconds, require_exchanges=require_exchanges)
    if interval is None:
        return None
    readings = interior_readings(timeline, interval, strict)
    if not physical_cpu_series(readings, width, bound_adjacent=strict):
        return None
    first, last = readings[0], readings[-1]
    covered = (last.started_ns - first.finished_ns) / 1e9
    cpu = last.cpu_seconds - first.cpu_seconds
    # /proc reports user and system times in integer ticks.
    rounding = 2 / first.ticks_per_second
    budget = capacity * seconds
    return {
        "lower": min(1, max(0, (cpu - rounding) / budget)),
        "upper": min(1, (cpu + rounding + width * (seconds - covered)) / budget),
        "target_interval_ns": interval,
        "sample_count": len(readings),
        "covered_seconds": covered,
        "cpu_seconds_delta": cpu,
        "clock_ticks_per_second": first.ticks_per_second,
    }


def thread_ticks_by_identity(point):
    return {
        (tid, start): ticks
        for tid, start, ticks in point["resources"].get("workload_threads", ())
        if all(type(value) is int and value >= 0 for value in (tid, start, ticks))
    }


def target_pressure(timeline, interval, cpu, seconds):
    """Use workload thread time and ready work on the target's listening sockets."""
    if not interval or not cpu:
        return None
    begin, end = interval
    rows = [
        row
        for row in timeline
        if row.get("phase") == "measurement-start" and within_traffic_interval(row, begin, end)
    ]
    if len(rows) < 3:
        return None
    first, last = rows[0], rows[-1]
    before, after = thread_ticks_by_identity(first), thread_ticks_by_identity(last)
    hz = cpu["clock_ticks_per_second"]
    elapsed = (last["sample_finished_monotonic_ns"] - first["clock"]["monotonic_ns"]) / 1e9
    thread_share = max(
        (
            max(0, after[thread] - ticks - 2) / (hz * seconds)
            for thread, ticks in before.items()
            if thread in after and 0 <= after[thread] - ticks <= hz * elapsed + 2
        ),
        default=0,
    )
    queues = [row["resources"].get("server_receive_queue") for row in rows]
    queued_share = sum(
        isinstance(queue, list)
        and len(queue) == 2
        and all(type(value) is int for value in queue)
        and 0 < queue[0] <= queue[1]
        for queue in queues
    ) / len(rows)
    return {
        "process_cpu_lower": cpu["lower"],
        "busiest_thread_cpu_lower": thread_share,
        "receive_queue_sample_share": queued_share,
        "sample_count": len(rows),
        "observed": cpu["lower"] >= 0.80 or thread_share >= 0.85 or queued_share >= 0.80,
    }


def within_traffic_interval(point, start, end):
    begin = point.get("clock", {}).get("monotonic_ns")
    finish = point.get("sample_finished_monotonic_ns")
    return type(begin) is int and type(finish) is int and start <= begin <= finish <= end


def traffic_edges(points, interval, *, cpu_width=None, process=None):
    """Select ordered interior samples spanning most of the native traffic interval."""
    if interval is None:
        return None
    start, end = interval
    selected = [point for point in points if within_traffic_interval(point, start, end)]
    if len(selected) < 2:
        return None
    if any(
        b["clock"]["monotonic_ns"] <= a["sample_finished_monotonic_ns"]
        for a, b in zip(selected, selected[1:])
    ):
        return None
    if process is not None and any(
        point["process"].get(k) != process[k]
        for point in selected
        for k in ("pid", "start_time_ticks")
    ):
        return None
    if cpu_width is not None and not physical_cpu_series(
        [cpu_reading(p) for p in selected], cpu_width
    ):
        return None
    first, last = selected[0], selected[-1]
    covered = last["clock"]["monotonic_ns"] - first["sample_finished_monotonic_ns"]
    if covered < 0.8 * (end - start):
        return None
    return first, last, covered


def traffic_cpu_share(
    points, interval, cores, *, include_tick_error=True, cpu_width=None, process=None
):
    if cores <= 0:
        return None
    width = (cpu_width or ceil(cores)) if include_tick_error else None
    edges = traffic_edges(points, interval, cpu_width=width, process=process)
    if not edges:
        return None
    first, last, covered = edges
    a, b = (point["process"].get("cpu_seconds") for point in (first, last))
    if not all(type(v) in (float, int) and isfinite(v) for v in (a, b)) or b < a:
        return None
    # Charge uncovered edges at full capacity so sampling gaps cannot hide saturation.
    rounding = 0
    if include_tick_error:
        rounding = 2 / first["clock_ticks_per_second"]
    duration = interval[1] - interval[0]
    edge_width = width if include_tick_error else cores
    return min(
        1.0, ((b - a + rounding) * 1e9 + edge_width * (duration - covered)) / (duration * cores)
    )
