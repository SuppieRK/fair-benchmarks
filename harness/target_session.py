"""Own target-side setup, checks, and resource samples for the timed runner."""

import os
from contextlib import contextmanager
from pathlib import Path
from time import monotonic_ns

from harness.corpus import CORPUS_FILE, catalog_fixture, file_corpus, read_rows
from harness.events import wire
from harness.lifecycle import (
    Target,
    expect_health,
    prepare_fixtures,
    process_fields,
    process_status,
)
from harness.measure import open_upload_writers, system_memory
from harness.peak_messages import signing_key
from harness.probes import complete_routes
from harness.runtime import sha256_file, source_hashes, write_json
from harness.verify import conformance, prepare_download_paths, verification_target


def cpu_topology(cpus):
    topology = Path("/sys/devices/system/cpu")
    if not set(cpus) <= os.sched_getaffinity(0):
        raise ValueError("Select CPU IDs available to this Linux process")
    cores = {}
    for cpu in cpus:
        core = topology / f"cpu{cpu}/topology"
        cores[cpu] = {
            key: int((core / key).read_text()) for key in ("physical_package_id", "core_id")
        }
    return cores


def check_cpu_cores(cpus):
    cores = cpu_topology(cpus)
    locations = {tuple(core.values()) for core in cores.values()}
    if len(locations) != len(cpus):
        raise ValueError("Select separate CPU IDs on distinct guest cores")
    return cores


def resource_limits(cpus):
    memory_bytes = int(system_memory()["MemTotal"].split()[0]) * 1024
    cpu_quotas, memory_quotas = [], []
    root = Path("/sys/fs/cgroup")
    memberships = Path("/proc/self/cgroup").read_text().splitlines()
    membership = next((line[3:] for line in memberships if line.startswith("0::")), None)
    legacy = any(
        {"cpu", "memory"}.intersection(line.split(":", 2)[1].split(",")) for line in memberships
    )
    visible = False
    if membership is not None and not legacy:
        group = (root / membership.lstrip("/")).resolve()
        visible = (
            group.is_relative_to(root)
            and group.is_dir()
            and (root / "cgroup.controllers").is_file()
        )
        while visible:
            cpu_limit = group / "cpu.max"
            if cpu_limit.is_file():
                quota, period = cpu_limit.read_text().split()
                if quota != "max":
                    cpu_quotas.append(int(quota) / int(period))
            memory_limit = group / "memory.max"
            if memory_limit.is_file():
                limit = memory_limit.read_text().strip()
                if limit != "max":
                    memory_quotas.append(int(limit))
            if group == root:
                break
            group = group.parent
    return {
        "cpu_capacity": min([len(cpus), *cpu_quotas]) if visible else None,
        "memory_limit_bytes": min([memory_bytes, *memory_quotas]) if visible else None,
        "machine_memory_bytes": memory_bytes,
        "cgroup_cpu_quota_cpus": min(cpu_quotas, default=None),
        "cgroup_memory_limit_bytes": min(memory_quotas, default=None),
        "cgroup_v2": membership is not None,
        "cgroup_limits_visible": visible,
    }


class LocalTargetSession:
    def __init__(self, adapter, workspace, cpus, *, load_cpus, bind_port=0):
        effective = cpus or tuple(sorted(os.sched_getaffinity(0)))
        self.limits = resource_limits(effective)
        cores = check_cpu_cores((*effective, *load_cpus)) if load_cpus else cpu_topology(effective)
        context = workspace / "evidence/target"
        context.mkdir(parents=True)
        fixtures = workspace / "fixtures"
        prepare_fixtures(fixtures)
        self.target = Target(
            adapter.prepare(workspace), context, fixtures, cpus=cpus, bind_port=bind_port
        )
        source_hashes(adapter, context / "source.sha256")
        machine = os.uname()
        location = "local-wsl2" if "microsoft" in machine.release.lower() else "local-linux"
        write_json(
            context / "host.json",
            {
                "location": location,
                "kernel": machine.release,
                "architecture": machine.machine,
                "target_cpus": sorted(effective),
                "guest_cores": cores,
                "resource_limits": self.limits,
            },
        )

    @contextmanager
    def running(self, scenario, *, seed):
        fixtures = self.target.fixtures
        if scenario == "catalog":
            (fixtures / "catalog.json").write_bytes(wire(catalog_fixture(seed)))
        if scenario == "download":
            file_corpus(
                self.target.context / "download", seed, 128, 128, 0, served=fixtures / "files"
            )
            self.target.download_paths = prepare_download_paths(fixtures)
            audit = verification_target(
                self.target.adapter,
                fixtures.parent / "audit-fixtures",
                self.target.context.parent / "download-audit",
                audit=True,
            )
            if audit.trace:
                with audit.running():
                    conformance(audit, "download")
        if scenario == "webhook":
            (fixtures / "signing-key").write_bytes(signing_key(seed))
        with self.target.running():
            conformance(self.target, scenario, measurement=scenario != "upload")
            yield f"http://127.0.0.1:{self.target.port}"
            complete_routes(self.target)

    def ready(self):
        expect_health(self.target.request("GET", "/health"))

    def warm_download_cache(self):
        files = self.target.fixtures / "files"
        rows = read_rows(self.target.context / "download" / CORPUS_FILE)
        size = 0
        for name, length, _ in rows:
            data = (files / name).read_bytes()
            assert len(data) == int(length), f"Download fixture {name} has unexpected length"
            size += len(data)
        return {"files": len(rows), "bytes": size}

    def verify_uploads(self, receipts):
        saved = {}
        failures = {}
        staged = {
            (stat.st_dev, stat.st_ino)
            for path in self.target.spool.rglob("*")
            if path.is_file()
            for stat in (path.stat(),)
        }
        for name, size, digest in receipts:
            path = self.target.uploads / f"{name}.bin"
            try:
                assert (
                    path.is_file() and not path.is_symlink() and path.stat().st_size == int(size)
                ), f"Upload {name} has no complete stored file"
                assert sha256_file(path) == digest, f"Stored upload {name} has incorrect bytes"
                stat = path.stat()
                assert (stat.st_dev, stat.st_ino) not in staged, (
                    f"Upload {name} still links to spool"
                )
            except AssertionError as error:
                failures[name] = str(error)
            except FileNotFoundError:
                failures[name] = f"Stored upload {name} disappeared during verification"
            else:
                saved[path] = name
        still_open = open_upload_writers(self.target, saved) if saved else {}
        for path, error in still_open.items():
            failures[saved.pop(path)] = error
        for path in saved:
            path.unlink()
        return failures

    def sample(self):
        fields = process_fields(self.target.pid)
        status = process_status(self.target.pid)
        return {
            "cpu_seconds": (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK"),
            "rss_kib": int(status["VmRSS"].split()[0]),
            "peak_rss_kib": int(status["VmHWM"].split()[0]),
            "cpus": sorted(os.sched_getaffinity(self.target.pid)),
            "cpu_capacity": self.limits["cpu_capacity"],
            "monotonic_ns": monotonic_ns(),
        }
