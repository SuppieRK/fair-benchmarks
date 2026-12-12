"""Configure continuous traffic and its local socket safety limits."""

from pathlib import Path

from harness.client_load import continuous_idle_limits
from harness.cycle_inputs import CANDIDATE_LAUNCHES
from harness.http_templates import MAX_CONNECTIONS
from harness.peak import CONTINUOUS_FIXTURE_RECIPES
from harness.verify import SCENARIOS

DEMAND_POLICY = "continuous-v1"
METHODOLOGY_VERSION = 1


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


def workload_settings(cpus, capacity=None):
    limits = {} if capacity is None else {"concurrency": socket_budget(capacity)}
    if limits.get("concurrency") == 0:
        raise ValueError("The generator has no sockets available for continuous load")
    return {
        scenario: {
            "seconds": 10,
            "repeat": 1,
            "launches": CANDIDATE_LAUNCHES,
            "warmup_seconds": 10,
            "load_cpus": cpus,
            "demand_policy": DEMAND_POLICY,
            **limits,
            **vars(continuous_idle_limits(scenario, {})),
            **(
                {"fixture_recipe": CONTINUOUS_FIXTURE_RECIPES[scenario]}
                if scenario in CONTINUOUS_FIXTURE_RECIPES
                else {}
            ),
        }
        for scenario in SCENARIOS
    }
