"""Size one continuous closed-loop load against the measured transfer path."""

from math import ceil
from pathlib import Path
from statistics import mean, median

from harness.client_load import continuous_idle_limits
from harness.corpus import EVENTS, FILES, ROOMS, WEBHOOK
from harness.cycle_inputs import CANDIDATE_LAUNCHES
from harness.http_templates import MAX_CONNECTIONS
from harness.peak import CONTINUOUS_FIXTURE_RECIPES
from harness.verify import SCENARIOS
from harness.window_quality import (
    HTTP_ENVELOPE_BYTES,
    TRANSFER_SECONDS,
    TRANSFER_STREAMS,
    transfer_rate,
    warmed_rtt_samples,
)

DEMAND_POLICY = "reference-path-v1"

# Representative body bytes per occupied slot. The verifier still uses actual
# bytes and timings. Replies with small JSON bodies use the envelope allowance.
BODY_BYTES = {
    "health": (0, len(b"ok\n")),
    "json": (mean(EVENTS), 0),
    "catalog": (48, 4096),
    "upload": (mean(FILES), 0),
    "download": (0, mean(FILES)),
    "webhook": (mean(WEBHOOK), 0),
    "websocket": (mean(ROOMS), 1.5 * mean(ROOMS)),
}


def reserve_socket_capacity():
    import resource

    first, last = map(int, Path("/proc/sys/net/ipv4/ip_local_port_range").read_text().split())
    # Leave ports for adjacent generator invocations while their sockets drain.
    ports = (last - first + 1) // 4
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    requested = 2 * ports if hard == resource.RLIM_INFINITY else min(2 * ports, hard)
    if soft != resource.RLIM_INFINITY and soft < requested:
        resource.setrlimit(resource.RLIMIT_NOFILE, (requested, hard))
        soft = requested
    return {
        "first_port": first,
        "last_port": last,
        "descriptors": None if soft == resource.RLIM_INFINITY else soft,
    }


def socket_budget(capacity):
    if not isinstance(capacity, dict):
        raise ValueError("Missing generator socket capacity")
    first, last, descriptors = (
        capacity.get(key) for key in ("first_port", "last_port", "descriptors")
    )
    if (
        type(first) is not int
        or type(last) is not int
        or not 1 <= first <= last <= 65_535
        or (descriptors is not None and (type(descriptors) is not int or descriptors < 2))
    ):
        raise ValueError("Invalid generator socket capacity")
    ports = (last - first + 1) // 4
    available = min(ports, descriptors // 2) if descriptors is not None else ports
    return min(MAX_CONNECTIONS, available)


def workload_settings(cpus):
    return {
        scenario: {
            "seconds": 10,
            "repeat": 1,
            "launches": CANDIDATE_LAUNCHES,
            "warmup_seconds": 10,
            "later_warmup_seconds": 5,
            "load_cpus": cpus,
            "demand_policy": DEMAND_POLICY,
            **vars(continuous_idle_limits(scenario, {})),
            **(
                {"fixture_recipe": CONTINUOUS_FIXTURE_RECIPES[scenario]}
                if scenario in CONTINUOUS_FIXTURE_RECIPES
                else {}
            ),
        }
        for scenario in SCENARIOS
    }


def continuous_workloads(reference, cpus, capacity):
    samples = warmed_rtt_samples(reference)
    upload = transfer_rate(reference, "upload", TRANSFER_SECONDS)
    download = transfer_rate(reference, "download", TRANSFER_SECONDS)
    if samples is None or upload is None or download is None:
        raise ValueError("Continuous load requires a verified reference route and socket capacity")
    sockets = socket_budget(capacity)
    if not sockets:
        raise ValueError("The generator has no sockets available for continuous load")
    rtt = median(samples) / 1e9
    settings = workload_settings(cpus)
    for scenario, (sent, received) in BODY_BYTES.items():
        path_rate = min(
            upload / (sent + HTTP_ENVELOPE_BYTES), download / (received + HTTP_ENVELOPE_BYTES)
        )
        # Keep a pool in flight on short routes where transfer time dominates idle RTT.
        concurrency = ceil(path_rate * rtt) + TRANSFER_STREAMS * len(cpus)
        settings[scenario]["concurrency"] = min(sockets, concurrency)
    return settings
