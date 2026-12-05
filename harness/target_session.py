"""Own target-side setup, checks, and resource samples for the timed runner."""

import os
from contextlib import contextmanager
from pathlib import Path

from harness.lifecycle import (
    Target,
    expect_health,
    prepare_fixtures,
    process_fields,
    process_status,
)
from harness.probes import complete_routes
from harness.runtime import source_hashes, write_json
from harness.verify import conformance


def check_cpu_cores(cpus):
    topology = Path("/sys/devices/system/cpu")
    if not set(cpus) <= os.sched_getaffinity(0):
        raise ValueError("Select CPU IDs available to this Linux process")
    cores = {}
    for cpu in cpus:
        core = topology / f"cpu{cpu}/topology"
        cores[cpu] = {
            key: int((core / key).read_text()) for key in ("physical_package_id", "core_id")
        }
    locations = {tuple(core.values()) for core in cores.values()}
    if len(locations) != len(cpus):
        raise ValueError("Select separate CPU IDs on distinct guest cores")
    return cores


class LocalTargetSession:
    def __init__(self, adapter, workspace, cpus, *, load_cpus):
        cores = check_cpu_cores((*cpus, *load_cpus))
        context = workspace / "evidence/target"
        context.mkdir(parents=True)
        fixtures = workspace / "fixtures"
        prepare_fixtures(fixtures)
        self.target = Target(adapter.prepare(workspace), context, fixtures, cpus=cpus)
        source_hashes(adapter, context / "source.sha256")
        machine = os.uname()
        location = "local-wsl2" if "microsoft" in machine.release.lower() else "local-linux"
        write_json(
            context / "host.json",
            {
                "location": location,
                "kernel": machine.release,
                "architecture": machine.machine,
                "target_cpus": sorted(cpus),
                "guest_cores": cores,
            },
        )

    @contextmanager
    def running(self, scenario):
        with self.target.running():
            conformance(self.target, scenario, measurement=True)
            yield f"http://127.0.0.1:{self.target.port}"
            complete_routes(self.target)

    def ready(self):
        expect_health(self.target.request("GET", "/health"))

    def sample(self):
        fields = process_fields(self.target.pid)
        status = process_status(self.target.pid)
        return {
            "cpu_seconds": (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK"),
            "rss_kib": int(status["VmRSS"].split()[0]),
            "peak_rss_kib": int(status["VmHWM"].split()[0]),
            "cpus": sorted(os.sched_getaffinity(self.target.pid)),
        }
