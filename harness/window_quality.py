"""Publication checks for external contention and directional path headroom."""

from dataclasses import dataclass
from math import isfinite
from statistics import median

NETWORK_SHARE_LIMIT = 0.80
RTT_SHARE_LIMIT = 0.80
MINIMUM_WARMUP_SECONDS = 15
PLATEAU_MINIMUM_SECONDS = 30
STEAL_SHARE_LIMIT = 0.05
TRANSFER_SECONDS = 5
TRANSFER_STREAMS = 4
TRANSFER_BLOCK_BYTES = 2 * 1024**2
V3_DIRECTIONS = {
    "json": ("upload", "download"),
    "upload": ("upload", "download"),
    "download": ("download",),
    "catalog": ("download",),
}


@dataclass(frozen=True)
class NetworkGate:
    minimum_seconds: int
    byte_field: str
    scenario_directions: dict | None = None
    http_byte_field: str | None = None

    def traffic(self, window, scenario):
        if self.http_byte_field and scenario not in {"webhook", "websocket"}:
            return window.get(self.http_byte_field)
        return window.get(self.byte_field)

    def directions(self, scenario):
        if self.scenario_directions is None:
            return ("upload", "download")
        return self.scenario_directions.get(scenario, ())


HTTP_BYTES_GATE = NetworkGate(15, "estimated_transfer_bytes", http_byte_field="http_message_bytes")
CYCLE_NETWORK_GATE = NetworkGate(
    TRANSFER_SECONDS, "estimated_transfer_bytes", http_byte_field="http_message_bytes"
)

NETWORK_GATES = {
    1: CYCLE_NETWORK_GATE,
    3: NetworkGate(30, "verified_body_bytes", V3_DIRECTIONS),
    4: NetworkGate(15, "estimated_transfer_bytes"),
    5: HTTP_BYTES_GATE,
    6: HTTP_BYTES_GATE,
    7: CYCLE_NETWORK_GATE,
    8: CYCLE_NETWORK_GATE,
    9: CYCLE_NETWORK_GATE,
    10: CYCLE_NETWORK_GATE,
}


# Common HTTP/1.1 start-line, headers and delimiters allowance in each direction.
HTTP_ENVELOPE_BYTES = 256


def http_transfer_bytes(requests, request_bytes, responses, response_bytes):
    return {
        "upload": request_bytes + requests * HTTP_ENVELOPE_BYTES,
        "download": response_bytes + responses * HTTP_ENVELOPE_BYTES,
    }


def transfer_rate(phase, direction, minimum_seconds):
    transfer = phase.get("transfer") if isinstance(phase, dict) else None
    reading = transfer.get(direction) if isinstance(transfer, dict) else None
    if (
        not isinstance(reading, dict)
        or type(reading.get("streams")) is not int
        or reading["streams"] != TRANSFER_STREAMS
    ):
        return None
    count = reading.get("verified_bytes")
    elapsed = reading.get("elapsed_ns")
    if (
        type(count) is int
        and count > 0
        and count % TRANSFER_BLOCK_BYTES == 0
        and type(elapsed) is int
        and elapsed >= minimum_seconds * 10**9
    ):
        return count * 1e9 / elapsed
    return None


def network_share(window, scenario, references, gate):
    traffic = gate.traffic(window, scenario)
    if not isinstance(traffic, dict):
        return None
    seconds = window.get("measured_seconds")
    if type(seconds) not in (int, float) or not isfinite(seconds) or seconds <= 0:
        return None
    shares = {}
    for direction in gate.directions(scenario):
        count = traffic.get(direction)
        carry_in = (window.get("traffic_warmup") or {}).get(
            "carry_in_request_bytes" if direction == "upload" else "carry_in_response_bytes", 0
        )
        rates = [
            transfer_rate((references or {}).get(phase), direction, gate.minimum_seconds)
            for phase in ("before", "after")
        ]
        if (
            type(count) is not int
            or count <= 0
            or type(carry_in) is not int
            or carry_in < 0
            or None in rates
        ):
            return None
        shares[direction] = (count + carry_in) / seconds / min(rates)
    return shares


def cpu_tick_span(start, end):
    # /proc/stat includes guest time in user/nice and allows iowait to decrease.
    rows = (start[:8], end[:8])
    if any(len(row) < 8 or any(type(t) is not int or t < 0 for t in row) for row in rows):
        return None
    delta = [b - a for a, b in zip(*rows, strict=True)]
    total = sum(delta)
    if any(t < 0 for i, t in enumerate(delta) if i != 4) or total < delta[7]:
        return None
    return total, delta[7]


def steal_shares(before, after):
    cpus = before.get("allocated_cpus")
    if not cpus or cpus != after.get("allocated_cpus"):
        return None
    shares = {}
    for cpu in cpus:
        key = f"cpu{cpu}"
        start = (before.get("host_cpu_ticks") or {}).get(key, [])
        end = (after.get("host_cpu_ticks") or {}).get(key, [])
        span = cpu_tick_span(start, end)
        if not span or not span[0]:
            return None
        shares[key] = span[1] / span[0]
    return shares


def bounded_steal(cpus, before, first, last, after, *, sampling=None):
    """Bound the worst core's native-window steal with interior and enclosing samples."""
    bounds = []
    for cpu in cpus or ():
        key = f"cpu{cpu}"
        samples = [(point or {}).get(key, [])[:8] for point in (before, first, last, after)]
        spans = [cpu_tick_span(start, end) for start, end in zip(samples, samples[1:])]
        if None in spans:
            return None
        if sampling is not None:
            times, hz = sampling
            # Eight independently quantized USER_HZ fields cover one CPU.
            if any(
                total > (right[1] - left[0]) * hz / 1e9 + 8
                for (total, _), left, right in zip(spans, times, times[1:])
            ):
                return None
        outer = sum(total for total, _ in spans)
        inner = spans[1][0]
        if inner <= 0 or outer < inner:
            return None
        bounds.append(
            (
                (samples[2][7] - samples[1][7]) / outer,
                min(1, (samples[3][7] - samples[0][7]) / inner),
            )
        )
    if not bounds:
        return None
    return {"lower": max(row[0] for row in bounds), "upper": max(row[1] for row in bounds)}


def steal_bound_verdict(bounds):
    if bounds is None:
        return "target_steal_unavailable"
    if bounds["lower"] >= STEAL_SHARE_LIMIT:
        return "target_cpu_steal"
    if bounds["upper"] >= STEAL_SHARE_LIMIT:
        return "target_steal_inconclusive"
    return "pass"


def steal_verdict(share):
    if share is None:
        return "target_steal_unavailable"
    if share >= STEAL_SHARE_LIMIT:
        return "target_cpu_steal"
    return "pass"


def numeric(value):
    return type(value) in (float, int) and isfinite(value)


def validate_cpu_floor(value):
    if isinstance(value, float) and 0.0 < value < 1.0:
        return value
    raise ValueError("Set minimum_target_busy to a CPU share strictly between zero and one")


def warmed_rtt_samples(reading):
    samples = reading.get("small") if isinstance(reading, dict) else None
    if (
        isinstance(samples, list)
        and len(samples) == 5
        and all(type(ns) is int and ns > 0 for ns in samples)
    ):
        return samples
    return None


def reference_rtt_ceiling(references, concurrency):
    if type(concurrency) is not int or concurrency <= 0:
        return None
    durations = []
    for phase in ("before", "after"):
        samples = warmed_rtt_samples((references or {}).get(phase))
        if samples is None:
            return None
        durations.extend(samples)
    return concurrency * 1e9 / median(durations)


def rtt_verdict(window, scenario, references, profile, *, methodology_version=7):
    concurrency = profile.get("concurrency")
    if methodology_version == 1:
        concurrency = (window.get("client_load") or {}).get("active")
        if scenario == "websocket" and type(concurrency) is int:
            concurrency = min(profile["concurrency"], concurrency * 8)
    ceiling = reference_rtt_ceiling(references, concurrency)
    window["rtt_ceiling_per_second"] = ceiling
    rate = window.get("goodput")
    if scenario == "websocket":
        completions = window.get(
            "correct"
            if methodology_version == 1 or methodology_version >= 8
            else "publisher_acknowledgments"
        )
        seconds = window.get("measured_seconds")
        rate = (
            completions / seconds
            if type(completions) is int and numeric(seconds) and seconds > 0
            else None
        )
    if not ceiling or not numeric(rate) or rate <= 0:
        return "rtt_evidence_missing"
    window["rtt_share"] = rate / ceiling
    return "rtt_limited" if window["rtt_share"] >= RTT_SHARE_LIMIT else "pass"


def target_cpu_verdict(window, profile):
    floor = validate_cpu_floor(profile.get("minimum_target_busy"))
    bounds = window.get("measured_target_cpu")
    if not bounds:
        return "target_cpu_evidence_missing"
    if bounds["lower"] >= floor:
        return "pass"
    return "target_not_saturated" if bounds["upper"] < floor else "target_cpu_inconclusive"


def bandwidth_verdict(window, scenario, references, gate):
    if gate.directions(scenario):
        shares = network_share(window, scenario, references, gate)
        window["network_share"] = shares
        if shares is None:
            return "network_evidence_missing"
        if max(shares.values()) >= NETWORK_SHARE_LIMIT:
            return "network_limited"
    return "pass"


def capacity_verdicts(window, scenario, references, version, profile):
    verdicts = [
        window.get("verdict", "measurement_missing"),
        bandwidth_verdict(window, scenario, references, NETWORK_GATES[version]),
        steal_verdict(window.get("target_steal_share")),
    ]
    if version == 1 or version >= 5:
        verdicts.append(
            rtt_verdict(window, scenario, references, profile, methodology_version=version)
        )
    return verdicts


def verified_count(window, seconds, concurrency):
    count = window.get("goodput_count")
    if (
        window.get("concurrency") == concurrency
        and window.get("measured_seconds") == seconds
        and type(count) is int
        and count > 0
        and window.get("goodput") == count / seconds
    ):
        return count
    return None


def plateau_verdict(window, scenario, references, profile):
    probe = window.get("concurrency_probe")
    concurrency = profile["concurrency"]
    if not probe or not probe.get("verdict") or probe.get("warmup_verdict") != "pass":
        return "concurrency_probe_inconclusive"
    verdicts = capacity_verdicts(probe, scenario, references, 6, {"concurrency": 2 * concurrency})
    probe["capacity_flags"] = list(dict.fromkeys(v for v in verdicts if v != "pass"))
    primary_count = verified_count(window, profile["seconds"], concurrency)
    probe_count = verified_count(probe, profile["seconds"], 2 * concurrency)
    if probe["capacity_flags"] or not primary_count or not probe_count:
        return "concurrency_probe_inconclusive"
    probe["goodput_ratio"] = probe_count / primary_count
    if 10 * probe_count < 9 * primary_count:
        return "throughput_regressed"
    return "target_not_saturated" if 10 * probe_count >= 11 * primary_count else "pass"


# High individual observations remain in evidence for cycle medians. A missing
# reading or a failed correctness, generator or warm-up check cannot be averaged away.
GENERATOR_SHARE_LIMIT = 0.90
SATURATION_REASONS = {"process_cpu_at_or_near_capacity", "lua_worker_saturation"}
CYCLE_DIAGNOSTICS = {
    "network_limited",
    "rtt_limited",
    "target_cpu_steal",
    "target_steal_inconclusive",
    "generator_limited",
}


def generator_cpu_verdict(window, scenario):
    cpu_fields = (
        ("generator_busy",)
        if scenario in {"webhook", "websocket"}
        else ("measurement_cpu_share_upper_bound", "verification_thread_share")
    )
    readings = [window.get(key) for key in cpu_fields]
    if "sender_cpu_share" in window:
        readings.append(window["sender_cpu_share"])
    if not all(numeric(value) and value >= 0 for value in readings):
        return "generator_evidence_missing"
    window["generator_share"] = max(readings)
    return "generator_limited" if window["generator_share"] >= GENERATOR_SHARE_LIMIT else "pass"


def fixture_verdict(window):
    verdict = window.get("verdict")
    reasons = set(window.get("generator_limit_reasons") or [])
    if verdict == "fixture_exhausted" or "fixture_corpus_exhausted" in reasons:
        return "fixture_exhausted"
    if verdict == "generator_limited" or reasons - SATURATION_REASONS:
        return "generator_evidence_invalid"
    return "pass"


def qualify_cycle_arm(window, scenario, references, profile, *, methodology_version=7):
    verdicts = capacity_verdicts(window, scenario, references, methodology_version, profile)
    if methodology_version == 1 and any((window.get("errors") or {}).values()):
        verdicts.append("transport_errors")
    if "target_steal_bounds" in window:
        verdicts.append(steal_bound_verdict(window["target_steal_bounds"]))
    verdicts.append(generator_cpu_verdict(window, scenario))
    client_load = window.get("client_load") or {}
    if client_load.get("qualified") is False or (
        (methodology_version == 1 or methodology_version >= 8)
        and client_load.get("qualified") is not True
    ):
        verdicts.append("insufficient_client_load")
    verdicts.append(fixture_verdict(window))
    if window.get("warmup_verdict") != "pass":
        verdicts.append("warmup_unverified")
    if not verified_count(window, profile["seconds"], profile["concurrency"]):
        verdicts.append("invalid_goodput_count")
    verdicts.extend(window.get("diagnostic_flags") or [])
    window["capacity_flags"] = list(dict.fromkeys(v for v in verdicts if v != "pass"))
    window["verdict"] = next(
        (v for v in window["capacity_flags"] if v not in CYCLE_DIAGNOSTICS), "pass"
    )


def summarize_baseline_capacity(windows, summary):
    flags = summary["flags"]
    bandwidth = {
        direction: median(w["network_share"][direction] for w in windows)
        for direction in ("upload", "download")
    }
    rtt = median(w["rtt_share"] for w in windows)
    steal = median(w["target_steal_share"] for w in windows)
    summary.update(
        median_network_share=bandwidth, median_rtt_share=rtt, median_target_steal_share=steal
    )
    generator = median(w["generator_share"] for w in windows)
    summary["median_generator_share"] = generator
    if generator >= GENERATOR_SHARE_LIMIT:
        flags.append("generator_limited")
    if max(bandwidth.values()) >= NETWORK_SHARE_LIMIT:
        flags.append("network_limited")
    if rtt >= RTT_SHARE_LIMIT:
        flags.append("rtt_limited")
    if any("target_steal_bounds" in window for window in windows):
        bounds = {
            key: median(w["target_steal_bounds"][key] for w in windows)
            for key in ("lower", "upper")
        }
        summary["median_target_steal_bounds"] = bounds
        verdict = steal_bound_verdict(bounds)
        if verdict != "pass":
            flags.append(verdict)
    elif steal >= STEAL_SHARE_LIMIT:
        flags.append("target_cpu_steal")


def cycle_qualification(windows, *, methodology_version=7):
    flags = []
    summary = {"flags": flags}
    if methodology_version == 7:
        summary["probe_ratio"] = None
    exhausted = any(
        arm.get("verdict") == "fixture_exhausted"
        or arm.get("warmup_verdict") == "fixture_exhausted"
        for window in windows
        for arm in (window, window.get("concurrency_probe") or {})
    )
    if exhausted:
        flags.append("fixture_exhausted")
    if [w["launch"] for w in windows] != list(range(1, 7)) or any(
        w["verdict"] != "pass" or w.get("warmup_verdict", "pass") != "pass" for w in windows
    ):
        flags.append(
            "incomplete_baseline_evidence"
            if methodology_version == 7
            else "incomplete_measurement_evidence"
        )
        return summary
    summarize_baseline_capacity(windows, summary)
    if methodology_version == 1 or methodology_version >= 8:
        summary["target_pressure_windows"] = sum(
            (window.get("target_pressure") or {}).get("observed") is True for window in windows
        )
        if summary["target_pressure_windows"] <= len(windows) // 2:
            flags.append("target_capacity_unconfirmed")
        return summary
    summarize_legacy_probes(windows, summary)
    return summary


def summarize_legacy_probes(windows, summary):
    flags = summary["flags"]
    probes = [w.get("concurrency_probe") for w in windows if w["launch"] in (2, 5)]
    if not all(
        probe
        and probe.get("verdict") == "pass"
        and probe.get("warmup_verdict", "pass") == "pass"
        and probe.get("capacity_flags") == []
        for probe in probes
    ):
        flags.append("concurrency_probe_inconclusive")
        return
    # All arms run ten seconds. Compare integer counts exactly at the boundaries.
    baseline = sorted(w["goodput_count"] for w in windows)
    denominator = baseline[2] + baseline[3]
    numerator = sum(p["goodput_count"] for p in probes)
    summary["probe_ratio"] = numerator / denominator
    if 100 * numerator >= 115 * denominator:
        flags.append("target_not_saturated")
    elif 100 * numerator < 85 * denominator:
        flags.append("throughput_regressed")


def qualify_window(
    window, scenario, references, methodology_version, *, profile=None, control=False
):
    if methodology_version != 1 and methodology_version < 7:
        qualify_legacy_window(window, scenario, references, methodology_version, profile, control)
        return
    qualify_cycle_arm(
        window, scenario, references, profile, methodology_version=methodology_version
    )
    if methodology_version == 7 and (probe := window.get("concurrency_probe")):
        qualify_cycle_arm(
            probe, scenario, references, {**profile, "concurrency": 2 * profile["concurrency"]}
        )


def qualify_legacy_window(window, scenario, references, methodology_version, profile, control):
    initial = window["verdict"]
    if initial != "pass" and (methodology_version < 5 or window.get("goodput") is None):
        return
    verdicts = capacity_verdicts(window, scenario, references, methodology_version, profile)
    if not control and methodology_version == 5:
        verdicts.append(target_cpu_verdict(window, profile))
    if methodology_version == 6 and window.get("warmup_verdict") != "pass":
        verdicts.append("warmup_unverified")
    if not control and methodology_version == 6:
        verdicts.append(plateau_verdict(window, scenario, references, profile))
    flags = list(dict.fromkeys(verdict for verdict in verdicts if verdict != "pass"))
    if methodology_version >= 5:
        window["capacity_flags"] = flags
    window["verdict"] = flags[0] if flags else "pass"
