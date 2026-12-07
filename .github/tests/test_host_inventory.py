"""Check host inventories and run archives without starting an adapter or generator."""

import io
import json
import os
import signal
import subprocess
import sys
import tarfile
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from harness import host_inventory, peak, target_session, target_worker
from harness.host_inventory import (
    mount_inventory,
    resource_limits,
    runner_identity,
    workspace_filesystem,
)


def test_cgroup_limits_use_visible_ancestors_and_mount_roots(tmp_path, monkeypatch):
    proc = tmp_path / "proc"
    (proc / "self").mkdir(parents=True)
    (proc / "meminfo").write_text(
        "MemTotal: 1048576 kB\nMemAvailable: 524288 kB\nSwapTotal: 0 kB\n"
    )
    (proc / "self/cgroup").write_text("0::/slice/job\n")
    group = tmp_path / "mount point"
    child = group / "slice/job"
    child.mkdir(parents=True)
    st_dev = os.stat(tmp_path).st_dev
    device = f"{os.major(st_dev)}:{os.minor(st_dev)}"
    mounted = str(group).replace(" ", r"\040")
    mountinfo = proc / "self/mountinfo"
    mountinfo.write_text(
        f"31 1 {device} / {tmp_path} rw - ext4 /dev/fixture rw\n"
        f"32 31 0:32 / {mounted} rw - cgroup2 cgroup rw\n"
    )
    (group / "cgroup.controllers").write_text("cpu memory cpuset\n")
    (child / "cpu.max").write_text("200000 100000\n")
    (child.parent / "cpu.max").write_text("15000 20000\n")
    (child / "cpuset.cpus.effective").write_text("0,2\n")
    (child / "cpuset.mems.effective").write_text("0\n")
    (child.parent / "memory.max").write_text("214748364\n")
    (child / "memory.high").write_text("200000000\n")
    (child.parent / "memory.swap.max").write_text("0\n")

    mounts = mount_inventory(proc)
    assert mounts[1].point == group
    assert workspace_filesystem(proc, mounts)["type"] == "ext4"
    report = resource_limits((0, 2), proc=proc)
    assert report["cpu_capacity"] == 0.75
    settings = report["visible_cgroup_controller_settings"]
    assert settings["cpu.max"] == [
        {"level": 0, "quota_us": 200000, "period_us": 100000},
        {"level": 1, "quota_us": 15000, "period_us": 20000},
    ]
    assert report["memory_limit_bytes"] == 214748364
    assert report["machine_memory_available_bytes"] == 536870912
    assert report["cgroup_effective_cpu_list"] == "0,2"
    assert report["cgroup_effective_memory_node_list"] == "0"
    assert settings["memory.high"] == [{"level": 0, "bytes": 200000000}]
    assert settings["memory.swap.max"] == [{"level": 1, "bytes": 0}]

    mountinfo.write_text(f"32 31 0:32 /slice {mounted}/slice rw - cgroup2 cgroup rw\n")
    (child.parent / "cgroup.controllers").write_text("cpu memory cpuset\n")
    report = resource_limits((0, 2), proc=proc)
    assert report["cpu_capacity"] is report["memory_limit_bytes"] is None
    assert report["visible_cgroup_cpu_quota_cpus"] == 0.75
    assert report["visible_cgroup_memory_limit_bytes"] == 214748364
    assert "above the mounted subtree" in report["cgroup_visibility_reason"]

    mountinfo.write_text(f"32 31 0:32 / {mounted} rw - cgroup2 cgroup rw\n")
    (group / "cgroup.type").write_text("domain\n")
    assert resource_limits((0, 2), proc=proc)["cpu_capacity"] is None

    (group / "cgroup.type").unlink()
    (child / "cpu.max").write_text("max 50000\n")
    (child / "memory.max").write_text("max\n")
    settings = resource_limits((0, 2), proc=proc)["visible_cgroup_controller_settings"]
    assert settings["cpu.max"][0] == {"level": 0, "quota_us": None, "period_us": 50000}
    assert settings["memory.max"][0] == {"level": 0, "bytes": None}
    (child / "cpu.max").unlink()
    (child / "memory.max").unlink()
    settings = resource_limits((0, 2), proc=proc)["visible_cgroup_controller_settings"]
    assert settings["cpu.max"][0]["level"] == settings["memory.max"][0]["level"] == 1

    original_read = host_inventory.optional_text

    def missing_placement(path):
        if path.name == "cpuset.cpus.effective":
            raise PermissionError("fixture cgroup placement is unreadable")
        return original_read(path)

    monkeypatch.setattr(host_inventory, "optional_text", missing_placement)
    report = resource_limits((0, 2), proc=proc)
    assert report["cpu_capacity"] == 0.75
    assert report["memory_limit_bytes"] == 214748364
    assert "PermissionError" in report["cgroup_unavailable"]["cpuset.cpus.effective"]

    (proc / "self/cgroup").write_text("0::/slice/job\n2:cpu,cpuacct:/test\n")
    report = resource_limits((0, 2), proc=proc)
    assert report["cpu_capacity"] is None
    assert report["memory_limit_bytes"] == 214748364
    assert "legacy" in report["cgroup_unavailable"]["cpu.max"]


def test_legacy_cgroup_capacity_stays_unknown(tmp_path):
    (tmp_path / "self").mkdir()
    (tmp_path / "self/cgroup").write_text("2:cpu,cpuacct:/test\n3:memory:/test\n")
    (tmp_path / "meminfo").write_text("MemTotal: 1048576 kB\n")
    limits = resource_limits((0, 1), proc=tmp_path, mounts=())
    assert limits["cpu_capacity"] is limits["memory_limit_bytes"] is None
    assert limits["machine_memory_bytes"] == 1073741824
    assert limits["cgroup_limits_visible"] is False
    assert "legacy" in limits["cgroup_unavailable"]["cpu.max"]


def test_missing_meminfo_records_unavailability_without_losing_cpu_limits(tmp_path):
    (tmp_path / "self").mkdir()
    (tmp_path / "self/cgroup").write_text("0::/\n")
    root = tmp_path / "cgroup"
    root.mkdir()
    (root / "cgroup.controllers").write_text("cpu memory")
    (tmp_path / "self/mountinfo").write_text(f"32 31 0:32 / {root} rw - cgroup2 cgroup rw\n")
    limits = resource_limits((0, 1), proc=tmp_path)
    assert limits["cpu_capacity"] == 2
    assert limits["memory_limit_bytes"] is None
    assert "Cannot read /proc/meminfo" in limits["memory_unavailable"]["machine_memory_bytes"]


def test_large_topology_fits_inventory_document_and_preserves_every_sibling():
    cpus = list(range(1536))
    siblings, groups = host_inventory.sibling_groups(
        cpus, lambda cpu, level: [cpu] if level == "core" else cpus
    )
    document = json.dumps({"cpu_siblings": siblings, "sibling_groups": groups}, indent=2)
    assert len(document.encode()) < 10 * 1024**2
    for cpu in cpus:
        assert groups[siblings[cpu]["core"]] == [cpu]
        assert groups[siblings[cpu]["package"]] == cpus


def test_github_inventory_uses_only_allowlisted_job_fields():
    environment = {
        "GITHUB_ACTIONS": "true",
        "GITHUB_RUN_ID": "18",
        "BENCHMARK_RUNNER_LABEL": "ubuntu-fixture",
        "BENCHMARK_RUNNER_ENVIRONMENT": "github-hosted",
        "ImageVersion": "fixture",
        "TOKEN": "private",
        "RUNNER_NAME": "internal-name",
    }
    details = runner_identity(environment)
    assert details["run_id"] == "18"
    assert details["label"] == "ubuntu-fixture"
    assert details["environment"] == "github-hosted"
    assert "private" not in details.values()
    assert "internal-name" not in details.values()
    assert details["job"] is None


@pytest.mark.parametrize("interrupt", [None, "setup", "before_archive", "archive"])
def test_archive_keeps_generator_inventory_when_tool_setup_stops(tmp_path, monkeypatch, interrupt):
    def fail(*args):
        if interrupt == "setup":
            raise KeyboardInterrupt
        raise ValueError("fixture tool build failure")

    monkeypatch.setattr(peak, "ZrkWindows", fail)
    if interrupt == "archive":
        bundle = peak.bundle

        def signal_during_archive(*args, **kwargs):
            signal.raise_signal(signal.SIGINT)
            return bundle(*args, **kwargs)

        monkeypatch.setattr(peak, "bundle", signal_during_archive)
    if interrupt == "before_archive":
        transition = peak.process_transition
        pending = True

        @contextmanager
        def signal_before_archive(signums):
            nonlocal pending
            if pending:
                pending = False
                signal.raise_signal(signal.SIGINT)
            with transition(signums):
                yield

        monkeypatch.setattr(peak, "process_transition", signal_before_archive)
    cpus = (min(os.sched_getaffinity(0)),)
    config = SimpleNamespace(
        scenario="health",
        concurrency=1,
        repeat=1,
        seconds=4,
        warmup_seconds=2,
        target_cpus=None,
        load_cpus=cpus,
        fixture_rate=None,
        target_profile=None,
    )
    adapter = SimpleNamespace(language="python", name="aiohttp")
    assert peak.measure_peak(adapter, config, tmp_path) == (130 if interrupt else 1)
    with tarfile.open(tmp_path / "evidence.tar.gz") as archive:
        inventory = json.loads(archive.extractfile("evidence/generator-host.json").read())
        assert inventory["role"] == "generator"
        assert inventory["interfaces"]["lo"]["loopback"]
        assert inventory["sibling_groups"][inventory["cpu_siblings"][str(cpus[0])]["core"]] == list(
            cpus
        )
        if interrupt in {"setup", "before_archive"}:
            assert (
                json.loads(archive.extractfile("evidence/result.json").read())["status"]
                == "interrupted"
            )
        assert inventory["cpu_ids"] == list(cpus)
        assert inventory["workspace_filesystem"]["capacity_bytes"] > 0
        assert (
            inventory["clock_anchor"]["monotonic_after_ns"]
            >= inventory["clock_anchor"]["monotonic_before_ns"]
        )


@pytest.mark.parametrize("interrupt", [False, True])
def test_worker_archives_inventory_when_adapter_setup_stops(tmp_path, monkeypatch, interrupt):
    def fail(*args):
        if interrupt:
            raise KeyboardInterrupt
        raise ValueError("fixture target build failure")

    descriptor = {
        "build_id": "prepared-fixture",
        "build_sha256": "1" * 64,
        "dependencies_sha256": "2" * 64,
        "launch_sha256": "3" * 64,
        "bundle_sha256": "4" * 64,
        "bundle_bytes": 4,
    }
    installed = tmp_path / "prepared-fixture/python/aiohttp"
    (installed / "evidence").mkdir(parents=True)
    (installed / "bundle-transfer.json").write_text(json.dumps({"bytes": 4, "sha256": "4" * 64}))
    monkeypatch.setattr(target_session, "reuse_prepared_build", lambda *args: object())
    monkeypatch.setattr(target_session, "prepare_fixtures", fail)
    monkeypatch.setattr(target_worker, "TARGET_LOCK", tmp_path / "target.lock")
    monkeypatch.setattr(target_worker, "protect_cleanup", lambda: None)
    monkeypatch.setattr(target_worker.signal, "alarm", lambda seconds: None)
    monkeypatch.setenv("BENCHMARK_VERIFIED_REVISION", "a" * 40)
    request = {
        "prepared_build": descriptor,
        "revision": "a" * 40,
        "scenario": "health",
        "backend_port": 8080,
        "lease_seconds": 30,
        "run_id": "b" * 32,
        "workspace_dir": str(tmp_path),
        "language": "python",
        "adapter": "aiohttp",
        "machine": {"plan": "fixture"},
        "traffic_path": "fixture TCP route",
    }
    archive_path, error = target_worker.target_archive(request, io.BytesIO(), io.BytesIO())
    assert error == ("KeyboardInterrupt" if interrupt else "fixture target build failure")
    with tarfile.open(archive_path) as archive:
        inventory = json.loads(archive.extractfile("evidence/target/host.json").read())
        assert inventory["role"] == "target"
        assert inventory["cpu_ids"] == sorted(os.sched_getaffinity(0))
        assert inventory["github_actions"] is None
        deployment = json.loads(archive.extractfile("evidence/target-deployment.json").read())
        assert deployment["declared_machine"]["plan"] == "fixture"
        assert deployment["traffic_path"] == "fixture TCP route"


def test_run_cli_preserves_archive_on_sigterm(tmp_path):
    program = """
import os
import signal
import sys
from harness import peak
from harness.__main__ import main as harness_main

def stop(*args):
    signal.raise_signal(signal.SIGTERM)

peak.ZrkWindows = stop
raise SystemExit(harness_main([
    "run", "--adapter", "aiohttp", "--language", "python", "--scenario", "health",
    "--concurrency", "1", "--load-cpus", str(min(os.sched_getaffinity(0))),
    "--target-cpus", str(max(os.sched_getaffinity(0))), "--out", sys.argv[1],
]))
"""
    result = subprocess.run(
        [sys.executable, "-c", program, tmp_path], capture_output=True, timeout=10
    )
    assert result.returncode == 143, result.stderr.decode()
    (archive_path,) = tmp_path.glob("*/evidence.tar.gz")
    with tarfile.open(archive_path) as archive:
        inventory = json.loads(archive.extractfile("evidence/generator-host.json").read())
        verdict = json.loads(archive.extractfile("evidence/result.json").read())
        profile = json.loads(archive.extractfile("evidence/profile.json").read())
    assert inventory["role"] == "generator"
    assert verdict["status"] == "interrupted"
    assert "SIGTERM" in verdict["failure"]["message"]
    assert profile["traffic_path"] == "loopback"
    assert profile["traffic_protocol"] == "HTTP/1.1"
