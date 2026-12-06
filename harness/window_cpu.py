"""Bound the serving process's CPU share during the generator's native measurement window."""

from math import isfinite
from typing import NamedTuple


class CpuReading(NamedTuple):
    started_ns: int
    finished_ns: int
    cpu_seconds: float
    ticks_per_second: int


def target_interval(native, invocation, seconds):
    start, cutoff = native.get("start_ns"), native.get("cutoff_ns")
    invoked = invocation.get("start", {}).get("monotonic_ns")
    exited = invocation.get("end", {}).get("monotonic_ns")
    if not all(type(ns) is int for ns in (invoked, start, cutoff, exited)):
        return None
    if not invoked <= start < cutoff <= exited or cutoff - start != seconds * 10**9:
        return None
    offsets = []
    for edge in ("start", "end"):
        bounds = (
            invocation.get("target_roundtrips", {})
            .get(edge, {})
            .get("target_minus_controller_monotonic_bounds_ns")
        )
        if (
            not isinstance(bounds, list)
            or len(bounds) != 2
            or not all(type(ns) is int for ns in bounds)
            or bounds[0] > bounds[1]
        ):
            return None
        offsets.append(bounds)
    if max(lo for lo, _ in offsets) > min(hi for _, hi in offsets):
        return None
    # Cover the uncertainty of both SSH clock exchanges, including possible drift.
    return start + max(hi for _, hi in offsets), cutoff + min(lo for lo, _ in offsets)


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
