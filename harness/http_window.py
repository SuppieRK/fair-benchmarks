"""Reconcile native HTTP/1.1 window counts with workload verification evidence."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from math import ceil
from mmap import ACCESS_READ, mmap

from harness.client_load import IdleLimits
from harness.corpus import FILES, read_rows

PHASES = ("measured", "drain")
TERMINALS = ("responses", "write_errors", "read_errors", "timeouts", "capture_errors")
FAILURES = TERMINALS[1:]
FILE_BOUNDS = tuple((lower + upper) // 2 for lower, upper in zip(FILES, FILES[1:]))
GOODPUT_UNITS = {
    "health": "verified_responses/s",
    "json": "verified_batches/s",
    "upload": "verified_files/s",
    "download": "verified_file_responses/s",
    "catalog": "verified_pages/s",
}


class TrafficEvidenceError(ValueError):
    """A fixed public failure code paired with a diagnostic for the live verifier."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def nonnegative(value):
    if type(value) is not int or value < 0:
        raise ValueError(f"Invalid HTTP window count: {value!r}")
    return value


def file_band(size):
    return sum(size >= boundary for boundary in FILE_BOUNDS) + 1


def shard_slot(connection, sequence, connections, workers):
    lanes = (connections - 1 - connection % workers) // workers + 1
    return sequence * lanes + connection // workers


def cyclic_slot(connection, sequence, count):
    return (connection * 8 + sequence) % count


def native_traffic_warmup(transport, seconds):
    proof = transport.get("traffic_warmup")
    if not isinstance(proof, dict):
        raise TrafficEvidenceError("traffic_warmup_missing", "Missing live workload warm-up")
    start, admissions, responses, failures = (
        nonnegative(proof.get(key))
        for key in ("start_ns", "admissions", "responses", "connect_failures")
    )
    active = proof.get("active")
    issued = transport["issued_by_connection"]
    if (
        transport["start_ns"] - start != seconds * 10**9
        or not isinstance(active, list)
        or len(active) != len(issued)
        or any(type(warmed) is not bool for warmed in active)
        or any(count and not warmed for count, warmed in zip(issued, active, strict=True))
        or not sum(active) <= responses <= admissions
    ):
        raise TrafficEvidenceError("traffic_warmup_invalid", "Invalid live workload warm-up")
    return {
        "start_ns": start,
        "admissions": admissions,
        "responses": responses,
        "connect_failures": failures,
        "connections": sum(active),
        "carry_in_request_bytes": nonnegative(proof.get("carry_in_request_bytes")),
        "carry_in_response_bytes": nonnegative(proof.get("carry_in_response_bytes")),
    }


def read_transport(report, seconds, connections):
    transport = report.get("closed_window") if isinstance(report, dict) else None
    if not isinstance(transport, dict) or nonnegative(transport.get("schema")) not in (3, 4, 5):
        raise ValueError("Missing supported zrk closed-window evidence")
    start, cutoff, drain_end = (
        nonnegative(transport.get(key)) for key in ("start_ns", "cutoff_ns", "drain_end_ns")
    )
    if cutoff - start != seconds * 1_000_000_000 or drain_end - cutoff != 1_000_000_000:
        raise ValueError("Invalid zrk cutoff or drain duration")
    if type(transport.get("drain_complete")) is not bool:
        raise ValueError("Missing zrk drain verdict")
    issued = nonnegative(transport.get("issued"))
    assigned = transport.get("issued_by_connection")
    if (
        not isinstance(assigned, list)
        or len(assigned) != connections
        or sum(map(nonnegative, assigned)) != issued
    ):
        raise ValueError("zrk admissions do not reconcile across connections")
    validate_transport_terminals(transport, assigned, issued, connections)
    request_bytes = nonnegative(transport.get("admitted_request_bytes"))
    if request_bytes < issued or bool(request_bytes) != bool(issued):
        raise ValueError("Invalid zrk admitted HTTP message bytes")
    if transport["schema"] == 5 and not isinstance(transport.get("traffic_warmup"), dict):
        raise TrafficEvidenceError("traffic_warmup_missing", "Missing live workload warm-up")
    return transport


def connection_occupancy(lane, requests, duration, *, live_warmup, warmed):
    if not isinstance(lane, dict) or type(lane.get("through_cutoff")) is not bool:
        raise ValueError("Invalid HTTP connection lifecycle")
    idle = nonnegative(lane.get("idle_ns"))
    gap = nonnegative(lane.get("longest_gap_ns"))
    carry_in = nonnegative(lane.get("carry_in_ns", 0)) if live_warmup else 0
    if not requests and not (live_warmup and warmed) and (gap, idle) != (duration, duration):
        raise ValueError("Inactive HTTP connection does not account for the whole window")
    if (
        not gap <= idle <= duration
        or idle > gap * (requests + 1)
        or carry_in > duration - idle
        or (carry_in and not warmed)
    ):
        raise ValueError("Impossible HTTP idle intervals")
    return idle, gap


def http_client_load(transport, limits):
    issued = transport["issued_by_connection"]
    lanes = transport.get("occupancy_by_connection")
    duration = transport["cutoff_ns"] - transport["start_ns"]
    if transport["schema"] < 4 or not isinstance(lanes, list) or len(lanes) != len(issued):
        raise TrafficEvidenceError(
            "missing_http_occupancy", "Missing per-connection scheduling evidence"
        )
    longest = worst_idle = 0
    sustained = True
    live_warmup = transport["schema"] == 5
    active = transport["traffic_warmup"]["active"] if live_warmup else [True] * len(issued)
    for requests, lane, warmed in zip(issued, lanes, active, strict=True):
        idle, gap = connection_occupancy(
            lane, requests, duration, live_warmup=live_warmup, warmed=warmed
        )
        if warmed:
            sustained &= requests > 0 and lane["through_cutoff"]
            longest = max(longest, gap)
            worst_idle = max(worst_idle, idle)
    return {
        "configured": sum(active),
        "active": sum(n > 0 for n in issued),
        "max_idle_share": worst_idle / duration,
        "max_idle_gap_ns": longest,
        "qualified": any(issued) and sustained and limits.accepts(worst_idle, longest, duration),
    }


def validate_transport_terminals(transport, assigned, issued, connections):
    terminals = []
    for phase in PHASES:
        values = transport.get(phase)
        if not isinstance(values, dict) or set(values) != set(TERMINALS):
            raise ValueError(f"Missing zrk {phase} terminal counters")
        terminals.append(sum(map(nonnegative, values.values())))
    outstanding = nonnegative(transport.get("outstanding_at_cutoff"))
    unresolved = nonnegative(transport.get("unresolved_after_drain"))
    if outstanding != issued - terminals[0] or unresolved != outstanding - terminals[1]:
        raise ValueError("zrk terminal counters do not reconcile")
    for key in (
        "cancellations",
        "after_drain",
        "watchdog_unavailable",
        "input_exhausted_connections",
    ):
        nonnegative(transport.get(key))
    if transport["cancellations"] + transport["after_drain"] > unresolved:
        raise ValueError("zrk unresolved dispositions do not reconcile")
    if outstanding > sum(count > 0 for count in assigned):
        raise ValueError("Too many outstanding HTTP requests for the connection profile")
    if transport["input_exhausted_connections"] > connections:
        raise ValueError("Invalid zrk exhausted connection count")


@dataclass
class Verification:
    correct: int = 0
    incorrect: int = 0
    deferred: int = 0
    response_bytes: int = 0
    payload_bytes: int = 0
    request_bytes: int = 0
    latency: Counter = field(default_factory=Counter)
    failures: Counter = field(default_factory=Counter)
    verified_receipt_bytes: int = 0

    @classmethod
    def from_row(cls, fields):
        correct, incorrect, deferred, response_bytes, payload_bytes = (
            nonnegative(int(value)) for value in fields[:5]
        )
        latency = Counter()
        for bin_ in fields[5].split(",") if fields[5] else ():
            bucket, count = (nonnegative(int(value)) for value in bin_.split("="))
            if not count or bucket in latency:
                raise ValueError("Invalid verified HTTP latency histogram")
            latency[bucket] = count
        if payload_bytes > response_bytes or (not correct and payload_bytes):
            raise ValueError("Invalid immediate HTTP response byte accounting")
        if sum(latency.values()) != correct:
            raise ValueError("Verified HTTP latency samples do not match completions")
        failures = Counter()
        for item in fields[6].split(",") if fields[6] else ():
            outcome, raw_count = item.split("=")
            count = nonnegative(int(raw_count))
            if outcome not in FAILURES or not count or outcome in failures:
                raise ValueError("Invalid HTTP size-band failure evidence")
            failures[outcome] = count
        request_bytes = nonnegative(int(fields[7])) if len(fields) == 8 else 0
        return cls(
            correct,
            incorrect,
            deferred,
            response_bytes,
            payload_bytes,
            request_bytes,
            latency,
            failures,
        )

    def merge(self, other):
        self.correct += other.correct
        self.incorrect += other.incorrect
        self.deferred += other.deferred
        self.response_bytes += other.response_bytes
        self.payload_bytes += other.payload_bytes
        self.request_bytes += other.request_bytes
        self.latency.update(other.latency)
        self.failures.update(other.failures)

    def verify_receipt(self, receipt, credited_bytes):
        self.response_bytes += len(receipt.body)
        if credited_bytes is None:
            self.incorrect += 1
        else:
            self.correct += 1
            self.payload_bytes += credited_bytes
            self.request_bytes += receipt.request_body_bytes
            self.verified_receipt_bytes += len(receipt.body)
            self.latency[(receipt.latency_ns + 9999) // 10000] += 1

    def summary(self):
        histogram = sorted((bucket * 10, count) for bucket, count in self.latency.items())
        p95 = None
        pending = ceil(0.95 * self.correct)
        for upper_us, count in histogram:
            pending -= count
            if pending <= 0:
                p95 = upper_us / 1000
                break
        return {
            "correct": self.correct,
            "incorrect": self.incorrect,
            "response_body_bytes": self.response_bytes,
            "verified_payload_bytes": self.payload_bytes,
            "verified_request_bytes": self.request_bytes,
            "verified_receipt_bytes": self.verified_receipt_bytes,
            "latency_samples": self.correct,
            "latency_histogram_us": histogram,
            "p95_ms": p95,
        }


@dataclass(frozen=True)
class Receipt:
    connection: int
    sequence: int
    phase: str
    latency_ns: int
    body: bytes
    request_body_bytes: int = 0


def worker_verification(path, worker, latency_limits):
    return worker_phase_rows(
        read_rows(path / f"worker-{worker}.window.tsv"), worker, latency_limits
    )


def worker_phase_rows(rows, worker, latency_limits):
    reports = {}
    for phase, band, *fields in rows:
        band = nonnegative(int(band))
        key = (phase, band)
        if (
            phase not in PHASES
            or band > len(FILE_BOUNDS) + 1
            or key in reports
            or len(fields) not in (7, 8)
        ):
            raise ValueError(f"Invalid HTTP verification row for worker {worker}")
        value = Verification.from_row(fields)
        if any(bucket * 10000 > latency_limits[phase] for bucket in value.latency):
            raise ValueError(f"Verified HTTP latency exceeds the {phase} boundary")
        if not band and value.failures:
            raise ValueError("Transport outcomes belong in file size-band evidence")
        if band and value.deferred:
            raise ValueError("Deferred receipts cannot appear in HTTP size-band counts")
        reports[key] = value
    if not all((phase, 0) in reports for phase in PHASES):
        raise ValueError(f"Missing HTTP verification totals for worker {worker}")
    return reports


@dataclass
class ConnectionTime:
    """Bounds on admitted request time inside the measured interval, in nanoseconds."""

    minimum: int = 0
    maximum: int = 0
    responses: int = 0
    late: int = 0

    def include(self, phase, low, high, count, duration, drain):
        if phase == "drain":
            # At least one measured nanosecond precedes cutoff. The last possible
            # terminal is drain_end - 1; only its pre-cutoff part occupied the lane.
            low = max(1, low - drain + 1)
            high = min(duration, high)
            self.late += count
        self.minimum += count * low
        self.maximum += count * high
        self.responses += count

    def verify(self, transport, lanes):
        duration = transport["cutoff_ns"] - transport["start_ns"]
        admitted = sum(transport["issued_by_connection"][lane] for lane in lanes)
        occupancy = [transport["occupancy_by_connection"][lane] for lane in lanes]
        busy = sum(duration - lane["idle_ns"] for lane in occupancy)
        if transport["schema"] == 5:
            busy -= sum(lane.get("carry_in_ns", 0) for lane in occupancy)
        if (
            self.late > len(lanes)
            or self.minimum > busy
            or (self.responses == admitted and busy > self.maximum)
        ):
            raise TrafficEvidenceError(
                "http_connection_time_mismatch",
                "HTTP response times cannot account for occupied connection time",
            )


def verify_histogram_time(evidence, transport, worker, workers):
    if transport["schema"] < 4:
        return
    duration = transport["cutoff_ns"] - transport["start_ns"]
    drain = transport["drain_end_ns"] - transport["cutoff_ns"]
    bounds = ConnectionTime()
    for phase in PHASES:
        for bucket, count in evidence[phase, 0].latency.items():
            high = bucket * 10_000
            bounds.include(phase, max(0, high - 9_999), high, count, duration, drain)
    bounds.verify(transport, range(worker - 1, len(transport["issued_by_connection"]), workers))


def keyed_receipts(path, worker, workers, issued, expected, latency_limits, *, transport=None):
    records = read_keyed_receipts(path, worker, workers, issued, expected, latency_limits)
    if transport is None or transport["schema"] < 4:
        yield from records
        return
    duration = latency_limits["measured"]
    drain = latency_limits["drain"] - duration
    timings = defaultdict(ConnectionTime)
    for record in records:
        timings[record.connection].include(
            record.phase, record.latency_ns, record.latency_ns, 1, duration, drain
        )
        yield record
    for lane, bounds in timings.items():
        bounds.verify(transport, [lane])


def read_keyed_receipts(path, worker, workers, issued, expected, latency_limits):
    receipts = path / f"worker-{worker}.receipts"
    observed = Counter()
    seen = {}
    if receipts.exists() and receipts.stat().st_size:
        with receipts.open("rb") as file, mmap(file.fileno(), 0, access=ACCESS_READ) as data:
            start = 0
            while start < len(data):
                end = data.find(b"\0", start)
                if end < 0:
                    raise ValueError("Truncated HTTP receipt evidence")
                connection, sequence, raw_phase, latency_ns, body = data[start:end].split(b"\t", 4)
                start = end + 1
                connection, sequence, latency_ns = map(int, (connection, sequence, latency_ns))
                phase = raw_phase.decode("ascii")
                if (
                    not 0 <= connection < len(issued)
                    or connection % workers + 1 != worker
                    or not seen.get(connection, -1) < sequence < issued[connection]
                    or phase not in PHASES
                    or (phase == "drain" and sequence != issued[connection] - 1)
                    or not 0 <= latency_ns < latency_limits[phase]
                ):
                    raise ValueError("Unreconciled HTTP receipt identity or phase")
                seen[connection] = sequence
                observed[phase] += 1
                yield Receipt(connection, sequence, phase, latency_ns, body)
    if any(observed[phase] != expected[phase] for phase in PHASES):
        raise ValueError(f"HTTP receipt file does not reconcile for worker {worker}")


def generator_utilization(transport, cpu_capacity, *, cpu_width=None):
    start, cutoff = (transport.get(key) for key in ("cpu_start", "cpu_cutoff"))
    if not isinstance(start, dict) or not isinstance(cutoff, dict):
        raise ValueError("Missing zrk CPU boundary samples")
    start_ns = nonnegative(start.get("monotonic_ns"))
    cutoff_ns = nonnegative(cutoff.get("monotonic_ns"))
    cpu_ns = nonnegative(cutoff.get("process_ns")) - nonnegative(start.get("process_ns"))
    measured_ns = transport["cutoff_ns"] - transport["start_ns"]
    lua_ns = nonnegative(transport.get("measured_max_lua_worker_ns"))
    if (
        (start_ns != transport["start_ns"] and transport["schema"] < 5)
        or cutoff_ns <= start_ns
        or start_ns >= transport["cutoff_ns"]
        or cpu_ns < 0
        or lua_ns > measured_ns
        or (transport["drain_complete"] and cutoff_ns < transport["cutoff_ns"])
    ):
        raise ValueError("Invalid zrk CPU boundary samples")
    cutoff_offset = cutoff_ns - transport["cutoff_ns"]
    # A late sample omits part of the window. Charge the gap at the available
    # CPU width and then divide by the quota used for the utilization limit.
    uncovered = max(0, start_ns - transport["start_ns"])
    upper_cpu_ns = cpu_ns + uncovered * (cpu_width or ceil(cpu_capacity))
    return {
        "generator_busy": cpu_ns / ((cutoff_ns - start_ns) * cpu_capacity),
        "measurement_cpu_share_upper_bound": upper_cpu_ns / (measured_ns * cpu_capacity),
        "verification_thread_share": lua_ns / measured_ns,
        "process_cpu_seconds_through_boundary_sample": cpu_ns / 1e9,
        "cpu_sample_interval_seconds": (cutoff_ns - start_ns) / 1e9,
        "cpu_sample_cutoff_offset_ns": cutoff_offset,
    }


def verify_worker_admissions(evidence, scenario, worker, workers, issued):
    summaries = [evidence[(phase, 0)] for phase in PHASES]
    if scenario in {"catalog", "upload"} and any(row.correct for row in evidence.values()):
        raise ValueError("Deferred HTTP workload credited a response without a keyed receipt")
    observed = sum(row.correct + row.incorrect + row.deferred for row in summaries)
    observed += sum(sum(row.failures.values()) for row in evidence.values())
    if observed > sum(issued[worker - 1 :: workers]):
        raise TrafficEvidenceError(
            "worker_admissions_mismatch",
            f"HTTP verification exceeds admissions for worker {worker}",
        )
    if scenario == "json":
        # Five required integer fields in the shortest possible JSON representation.
        minimum = len(b'{"accepted":0,"clicks":0,"durationMsTotal":0,"idSum":0,"noteBytes":0}')
        if any(row.response_bytes < row.correct * minimum for row in summaries):
            raise TrafficEvidenceError(
                "response_body_mismatch", "Invalid verified JSON receipt size"
            )
    if scenario == "health" and any(
        row.payload_bytes != row.correct * 3
        or (not row.incorrect and row.response_bytes != row.payload_bytes)
        for row in summaries
    ):
        raise TrafficEvidenceError(
            "response_body_mismatch",
            "Invalid verified health response size: response bytes do not reconcile",
        )


def verified_worker_receipts(path, scenario, workers, transport, latency_limits, by_phase):
    issued = transport["issued_by_connection"]
    for worker in range(1, workers + 1):
        evidence = worker_verification(path, worker, latency_limits)
        verify_worker_admissions(evidence, scenario, worker, workers, issued)
        if scenario not in ("upload", "catalog"):
            verify_histogram_time(evidence, transport, worker, workers)
        for key, metrics in evidence.items():
            by_phase.setdefault(key, Verification()).merge(metrics)
        expected = {phase: evidence[(phase, 0)].deferred for phase in PHASES}
        yield from keyed_receipts(
            path, worker, workers, issued, expected, latency_limits, transport=transport
        )


def verified_file_bands(by_phase, phase, scenario, counts, terminal):
    bands = {
        str(band): {**metrics.summary(), **{key: metrics.failures[key] for key in FAILURES}}
        for (bucket_phase, band), metrics in sorted(by_phase.items())
        if bucket_phase == phase and band
    }
    band_latency = Counter()
    for (bucket_phase, band), metrics in by_phase.items():
        if bucket_phase == phase and band:
            band_latency.update(metrics.latency)
    if scenario in {"upload", "download"} and (
        band_latency != counts.latency
        or any(
            sum(band[field] for band in bands.values()) != value
            for field, value in (
                ("correct", counts.correct),
                ("incorrect", counts.incorrect),
                ("response_body_bytes", counts.response_bytes),
                ("verified_payload_bytes", counts.payload_bytes),
                *((key, terminal[key]) for key in FAILURES),
            )
        )
    ):
        raise ValueError(f"HTTP {phase} size-band evidence does not reconcile")
    return bands


def verify_response_bytes(
    transport, phase, body_bytes, correct, scenario, *, length_digits=0, strict=True
):
    count = transport[phase]["responses"]
    if body_bytes != nonnegative(transport.get(f"{phase}_response_body_bytes")):
        raise TrafficEvidenceError(
            "response_body_mismatch", f"HTTP {phase} response bytes do not reconcile"
        )
    wire = nonnegative(transport.get(f"{phase}_response_bytes"))
    # Even HTTP/1.1 with an empty reason phrase and no header fields needs both CRLFs.
    framing = count
    if strict:
        media = {"health": "text/plain;charset=utf-8", "download": "application/octet-stream"}.get(
            scenario, "application/json"
        )
        framing = count * len(b"HTTP/1.1 200 \r\n\r\n")
        framing += correct * len(f"Content-Type:{media}\r\nCache-Control:no-store\r\n")
        if scenario == "download":
            framing += correct * len(b"Content-Length:\r\n") + length_digits
    if wire < body_bytes + framing or bool(wire) != bool(count):
        raise TrafficEvidenceError(
            "response_framing_missing", f"Invalid zrk {phase} HTTP message bytes"
        )


def verified_phase_counts(by_phase, transport, scenario, *, strict=True):
    groups = {}
    for phase in PHASES:
        counts = by_phase[(phase, 0)]
        terminal = transport[phase]
        # Each seeded download size stays within its band's decimal width.
        digits = sum(
            row.correct * len(str(FILES[band - 1]))
            for (bucket_phase, band), row in by_phase.items()
            if bucket_phase == phase and band
        )
        verify_response_bytes(
            transport,
            phase,
            counts.response_bytes,
            counts.correct,
            scenario,
            length_digits=digits,
            strict=strict,
        )
        if counts.correct + counts.incorrect != terminal["responses"]:
            raise ValueError(f"HTTP {phase} response verification does not reconcile")
        bands = verified_file_bands(by_phase, phase, scenario, counts, terminal)
        groups[phase] = {**terminal, **counts.summary(), "by_file_size_band": bands}
    return groups


def verify_deferred_receipts(receipts, verify, by_phase):
    if verify is None:
        if next(receipts, None) is not None:
            raise ValueError("Unexpected deferred HTTP receipt")
        return
    for receipt, credited_bytes, size in verify(receipts):
        by_phase[(receipt.phase, 0)].verify_receipt(receipt, credited_bytes)
        if size is not None:
            band = by_phase.setdefault((receipt.phase, file_band(size)), Verification())
            band.verify_receipt(receipt, credited_bytes)


def reconcile_http_window(
    path,
    report,
    seconds,
    scenario,
    connections,
    workers,
    verify=None,
    *,
    cpu_capacity=None,
    idle_limits=IdleLimits(),
):
    transport = read_transport(report, seconds, connections)
    issued = transport["issued_by_connection"]
    latency_limits = {
        "measured": transport["cutoff_ns"] - transport["start_ns"],
        "drain": transport["drain_end_ns"] - transport["start_ns"],
    }
    by_phase = {(phase, 0): Verification() for phase in PHASES}

    receipts = verified_worker_receipts(
        path, scenario, workers, transport, latency_limits, by_phase
    )
    verify_deferred_receipts(receipts, verify, by_phase)

    groups = verified_phase_counts(by_phase, transport, scenario)
    measured, late = (groups[phase] for phase in PHASES)
    for metrics in measured["by_file_size_band"].values():
        metrics["verified_bytes_per_second"] = metrics["verified_payload_bytes"] / seconds
    errors = {key: measured[key] + late[key] for key in TERMINALS if key != "responses"}
    errors["unresolved_after_drain"] = transport["unresolved_after_drain"]
    diagnostics = report.get("errors")
    if not isinstance(diagnostics, dict):
        raise ValueError("Missing zrk diagnostic counters")
    errors["connect"] = nonnegative(diagnostics.get("connect"))

    configuration = report.get("config")
    if not isinstance(configuration, dict):
        raise ValueError("Missing zrk connection configuration")
    launched = configuration.get("launched")
    worker_failures = transport["watchdog_unavailable"]
    if nonnegative(launched) > connections or any(issued[launched:]):
        raise ValueError("Invalid zrk connection launch count")
    verified_body_bytes = {"download": measured["verified_payload_bytes"]}
    if scenario == "upload":
        verified_body_bytes = {
            "upload": measured["verified_request_bytes"],
            "download": measured["verified_receipt_bytes"],
        }
    elif scenario == "json":
        verified_body_bytes["upload"] = measured["verified_request_bytes"]
    return {
        **generator_utilization(transport, cpu_capacity or workers, cpu_width=workers),
        **(
            {"client_load": http_client_load(transport, idle_limits)}
            if transport["schema"] >= 4
            else {}
        ),
        "measured_seconds": seconds,
        "verified_body_bytes": verified_body_bytes,
        "http_message_bytes": {
            "upload": transport["admitted_request_bytes"],
            "download": transport["measured_response_bytes"],
        },
        "issued": transport["issued"],
        "issued_by_connection": issued,
        "reported_completions": measured["responses"],
        "correct": measured["correct"],
        "wrong": measured["incorrect"] + late["incorrect"],
        "correct_completion_share": (
            measured["correct"] / transport["issued"]
            if transport["drain_complete"] and transport["issued"]
            else None
        ),
        "outstanding_at_cutoff": transport["outstanding_at_cutoff"],
        "unresolved_after_drain": transport["unresolved_after_drain"],
        "late_correct": late["correct"],
        "p95_ms": measured["p95_ms"],
        "verified_bytes": measured["verified_payload_bytes"],
        "verified_bytes_per_second": measured["verified_payload_bytes"] / seconds,
        "goodput_unit": GOODPUT_UNITS[scenario],
        "latency_scope": "request_admission_to_final_response_parse",
        "file_size_band_boundaries_bytes": FILE_BOUNDS
        if scenario in {"upload", "download"}
        else (),
        "window": {key: transport[key] for key in ("start_ns", "cutoff_ns", "drain_end_ns")},
        "window_complete": transport["drain_complete"],
        "groups": groups,
        "errors": errors,
        "generator_capacity": {
            "connections_launched": launched,
            "cpu_capacity": cpu_capacity or workers,
            "watchdogs_unavailable": worker_failures,
            "exhausted_connections": transport["input_exhausted_connections"],
        },
        "generator_unavailable": launched != connections
        or (transport["schema"] < 5 and not all(issued))
        or bool(worker_failures),
        "corpus_exhausted": bool(transport["input_exhausted_connections"]),
    }


def file_admissions(report, offered):
    measured, drain = (report["groups"][phase]["by_file_size_band"] for phase in PHASES)
    bands = {}
    for band in sorted(set(offered) | set(measured) | set(drain)):
        issued = offered.get(band, {}).get("issued", 0)
        on_time, late = measured.get(band, {}), drain.get(band, {})
        counted = ("correct", "incorrect", *FAILURES)
        outstanding = issued - sum(on_time.get(key, 0) for key in counted)
        unresolved = outstanding - sum(late.get(key, 0) for key in counted)
        if unresolved < 0:
            raise ValueError(f"HTTP size-band {band} terminals exceed admissions")
        bands[band] = {
            "issued": issued,
            "outstanding_at_cutoff": outstanding,
            "unresolved_after_drain": unresolved,
        }
    for key in ("issued", "outstanding_at_cutoff", "unresolved_after_drain"):
        if sum(band[key] for band in bands.values()) != report[key]:
            raise ValueError(f"HTTP size-band {key} evidence does not reconcile")
    return bands
