"""Publication checks for external contention and directional path headroom."""

from dataclasses import dataclass
from math import isfinite

NETWORK_SHARE_LIMIT = 0.80
STEAL_SHARE_LIMIT = 0.05
TRANSFER_SECONDS = 15
TRANSFER_STREAMS = 4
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

    def directions(self, scenario):
        if self.scenario_directions is None:
            return ("upload", "download")
        return self.scenario_directions.get(scenario, ())


NETWORK_GATES = {
    3: NetworkGate(30, "verified_body_bytes", V3_DIRECTIONS),
    4: NetworkGate(TRANSFER_SECONDS, "estimated_transfer_bytes"),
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
    if not isinstance(reading, dict) or reading.get("streams") != TRANSFER_STREAMS:
        return None
    count = reading.get("verified_bytes")
    elapsed = reading.get("elapsed_ns")
    if (
        type(count) is int
        and count > 0
        and type(elapsed) is int
        and elapsed >= minimum_seconds * 10**9
    ):
        return count * 1e9 / elapsed
    return None


def network_share(window, directions, references, gate):
    traffic = window.get(gate.byte_field)
    if not isinstance(traffic, dict):
        return None
    seconds = window.get("measured_seconds")
    if type(seconds) not in (int, float) or not isfinite(seconds) or seconds <= 0:
        return None
    shares = {}
    for direction in directions:
        count = traffic.get(direction)
        rates = [
            transfer_rate((references or {}).get(phase), direction, gate.minimum_seconds)
            for phase in ("before", "after")
        ]
        if type(count) is not int or count <= 0 or None in rates:
            return None
        shares[direction] = count / seconds / min(rates)
    return shares


def steal_shares(before, after):
    cpus = before.get("allocated_cpus")
    if not cpus or cpus != after.get("allocated_cpus"):
        return None
    shares = {}
    for cpu in cpus:
        key = f"cpu{cpu}"
        start = (before.get("host_cpu_ticks") or {}).get(key, [])
        end = (after.get("host_cpu_ticks") or {}).get(key, [])
        if min(len(start), len(end)) < 8:
            return None
        # Linux includes guest and guest_nice in user and nice already.
        delta = [b - a for a, b in zip(start[:8], end[:8], strict=True)]
        total = sum(delta)
        if min(delta) < 0 or total == 0:
            return None
        shares[key] = delta[7] / total
    return shares


def steal_verdict(share):
    if share is None:
        return "target_steal_unavailable"
    if share >= STEAL_SHARE_LIMIT:
        return "target_cpu_steal"
    return "pass"


def qualify_window(window, scenario, references, methodology_version):
    if window["verdict"] != "pass":
        return
    gate = NETWORK_GATES[methodology_version]
    directions = gate.directions(scenario)
    if directions:
        shares = network_share(window, directions, references, gate)
        window["network_share"] = shares
        if shares is None:
            window["verdict"] = "network_evidence_missing"
        elif max(shares.values()) >= NETWORK_SHARE_LIMIT:
            window["verdict"] = "network_limited"
    if window["verdict"] == "pass":
        window["verdict"] = steal_verdict(window.get("target_steal_share"))
