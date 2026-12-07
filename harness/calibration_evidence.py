"""Reconcile the timing of the remote CPU, HTTP and runner CPU calibration stages."""

from harness.window_cpu import clock_drift_ns


def span(stage):
    start, end = stage["start_ns"], stage["end_ns"]
    if not (type(start) is int and type(end) is int and 0 <= start < end):
        raise ValueError("Invalid calibration span")
    return start, end


def sample_stages(samples, stages, keys):
    if set(samples) != set(keys) or set(stages) != set(keys):
        raise ValueError("Missing calibration sample group")
    for key in keys:
        start, end = span(stages[key])
        readings = [stages[key]["warmup_ns"], *samples[key]]
        if (
            len(readings) != 6
            or any(type(t) is not int or t <= 0 for t in readings)
            or sum(readings) > end - start
        ):
            raise ValueError("Calibration samples exceed their stage")
        yield start, end


def cpu_stages(reference, role):
    readings = reference[role]
    if not isinstance(readings, dict) or not readings:
        raise ValueError("Missing calibration CPU samples")
    return list(sample_stages(readings, reference[role + "_stages"], sorted(readings, key=int)))


def ordered(spans):
    return all(a[1] <= b[0] for a, b in zip(spans, spans[1:]))


def direction_span(transfer):
    start, end = span(transfer)
    warmup = transfer["warmup_start_ns"]
    elapsed = transfer["elapsed_ns"]
    if (
        type(warmup) is not int
        or not 0 <= warmup < start
        or type(elapsed) is not int
        or elapsed != end - start
    ):
        raise ValueError("Invalid transfer timing")
    return warmup, end


def calibration_fits(phase, reference, lifetimes, side):
    try:
        request = span(reference["target_request"])
        remote = cpu_stages(reference, "target_cpu")
        if side == "before" and any(
            remote[-1][1] > row["startup"]["started_monotonic_ns"] for row in lifetimes
        ):
            return False
        if side == "after" and any(
            remote[0][0] < row["shutdown"]["finished_monotonic_ns"] for row in lifetimes
        ):
            return False
        roundtrip = request[1] - request[0]
        if not ordered(remote) or remote[-1][1] - remote[0][0] > roundtrip + clock_drift_ns(
            roundtrip
        ):
            return False
        payloads = {k: reference[k] for k in ("small", "bulk")}
        local = [
            request,
            *sample_stages(payloads, reference["payload_stages"], ("small", "bulk")),
            *(direction_span(reference["transfer"][k]) for k in ("upload", "download")),
            *cpu_stages(reference, "generator_cpu"),
        ]
        return (
            ordered(local)
            and phase["start"]["monotonic_ns"] <= local[0][0]
            and local[-1][1] <= phase["end"]["monotonic_ns"]
        )
    except TypeError, KeyError, ValueError:
        return False
