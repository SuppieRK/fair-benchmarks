"""Bound the serving process's CPU share during the generator's native measurement window."""

from math import isfinite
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


def exchange_bounds(exchange, boundary):
    bounds = exchange.get("target_minus_controller_monotonic_bounds_ns")
    if (
        not isinstance(bounds, list)
        or len(bounds) != 2
        or not all(type(ns) is int for ns in bounds)
        or bounds[0] > bounds[1]
    ):
        return None
    if "controller_before" not in exchange and "controller_after" not in exchange:
        return ClockBounds(boundary, boundary, *bounds)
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


def target_interval(native, invocation, seconds):
    start, cutoff = native.get("start_ns"), native.get("cutoff_ns")
    invoked = invocation.get("start", {}).get("monotonic_ns")
    exited = invocation.get("end", {}).get("monotonic_ns")
    if not all(type(ns) is int for ns in (invoked, start, cutoff, exited)):
        return None
    if not invoked <= start < cutoff <= exited or cutoff - start != seconds * 10**9:
        return None
    phases = invocation.get("target_roundtrips", {})
    first = exchange_bounds(phases.get("start", {}), invoked)
    last = exchange_bounds(phases.get("end", {}), exited)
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


def interior_readings(timeline, interval):
    for point in timeline:
        if point.get("phase") != "measurement-start":
            continue
        start = point["clock"].get("monotonic_ns")
        finish = point.get("sample_finished_monotonic_ns")
        cpu = point["process"].get("cpu_seconds")
        hz = point.get("clock_ticks_per_second")
        if (
            type(start) is int
            and type(finish) is int
            and interval[0] <= start <= finish < interval[1]
            and type(cpu) in (float, int)
            and isfinite(cpu)
            and cpu >= 0
            and type(hz) is int
            and hz > 0
        ):
            yield CpuReading(start, finish, cpu, hz)


def measured_cpu_share(native, invocation, timeline, target, seconds):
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
    interval = target_interval(native, invocation, seconds)
    if interval is None:
        return None
    readings = list(interior_readings(timeline, interval))
    if len(readings) < 2:
        return None
    if any(
        first.finished_ns >= second.started_ns
        or first.cpu_seconds > second.cpu_seconds
        or first.ticks_per_second != second.ticks_per_second
        for first, second in zip(readings, readings[1:])
    ):
        return None
    first, last = readings[0], readings[-1]
    covered = (last.started_ns - first.finished_ns) / 1e9
    cpu = last.cpu_seconds - first.cpu_seconds
    # /proc reports user and system times in integer ticks.
    rounding = 2 / first.ticks_per_second
    if cpu - rounding > width * (last.finished_ns - first.started_ns) / 1e9:
        return None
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


def traffic_edges(points, interval):
    """Select ordered interior samples spanning most of the native traffic interval."""
    if interval is None:
        return None
    start, end = interval
    selected = []
    for point in points:
        begin = point.get("clock", {}).get("monotonic_ns")
        finish = point.get("sample_finished_monotonic_ns")
        if type(begin) is int and type(finish) is int and start <= begin <= finish <= end:
            if selected and begin <= selected[-1]["sample_finished_monotonic_ns"]:
                return None
            selected.append(point)
    if len(selected) < 2:
        return None
    first, last = selected[0], selected[-1]
    covered = last["clock"]["monotonic_ns"] - first["sample_finished_monotonic_ns"]
    if covered < 0.8 * (end - start):
        return None
    return first, last, covered


def traffic_cpu_share(points, interval, cores, *, include_tick_error=True):
    edges = traffic_edges(points, interval)
    if not edges or cores <= 0:
        return None
    first, last, covered = edges
    a, b = (point["process"].get("cpu_seconds") for point in (first, last))
    if not all(type(v) in (float, int) and isfinite(v) for v in (a, b)) or b < a:
        return None
    # Charge uncovered edges at full capacity so sampling gaps cannot hide saturation.
    rounding = 0
    if include_tick_error:
        hz = first.get("clock_ticks_per_second")
        if type(hz) is not int or hz <= 0 or last.get("clock_ticks_per_second") != hz:
            return None
        rounding = 2 / hz  # User and system time are independent integer counters.
    duration = interval[1] - interval[0]
    return min(1.0, ((b - a + rounding) * 1e9 / cores + duration - covered) / duration)
