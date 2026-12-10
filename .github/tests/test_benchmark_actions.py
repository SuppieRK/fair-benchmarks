"""Verify the Actions cohort plumbing without launching a benchmark."""

import json
import os
import subprocess
import sys
from contextlib import contextmanager, nullcontext
from pathlib import Path
from time import monotonic, sleep
from types import SimpleNamespace

import pytest

from harness import benchmark_actions, benchmark_hosting, host_inventory
from harness.benchmark_hosting import CONNECTION_FILE
from harness.remote_target import TargetProfile
from harness.runtime import read_json, write_json
from harness.verify import SCENARIOS

REFERENCE = {
    "small": [143_000_000] * 5,
    "transfer": {
        direction: {"streams": 4, "verified_bytes": blocks * 2 * 1024**2, "elapsed_ns": 5 * 10**9}
        for direction, blocks in (("upload", 64), ("download", 32))
    },
}
SOCKET_CAPACITY = {"first_port": 32768, "last_port": 65535, "descriptors": None}


@pytest.fixture
def runner(tmp_path, monkeypatch):
    values = {
        "GITHUB_ACTIONS": "true",
        "BENCHMARK_STARTED": str(monotonic()),
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REF": "refs/heads/main",
        "BENCHMARK_RUNNER_ENVIRONMENT": "github-hosted",
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_SHA": "a" * 40,
        "GITHUB_RUN_ID": "10",
        "GITHUB_RUN_ATTEMPT": "2",
        "BENCHMARK_SCENARIO": "health",
        "BENCHMARK_SERVER": "java/javalin",
        "BENCHMARK_BUNDLE_METADATA": json.dumps(
            {
                role: {"sha256": "c" * 64, "bytes": 50}
                for role in ("control", "candidate", "conformance", "jdk", "release")
            }
        ),
        "BENCHMARK_TARGET_PROFILE": json.dumps(
            {
                "ssh_destination": "user@old-target",
                "checkout": "/checkout",
                "python": "/bench/bin/python",
                "workspace_dir": "/runs",
                "revision": "a" * 40,
                "backend_port": 8080,
                "benchmark_endpoint": "http://old-target:8080",
                "traffic_path": "test TCP forwarding",
                "lease_seconds": 900,
            }
        ),
        "BENCHMARK_SSH_DESTINATION": "user@target.example.test",
        "BENCHMARK_ENDPOINT": "http://target.example.test:8080",
        "BENCHMARK_SSH_PRIVATE_KEY": "test-private-key",
        "BENCHMARK_SSH_HOST_KEYS": "known-host-key",
    }
    monkeypatch.setattr(benchmark_actions, "measurement_revision", lambda revision: "f" * 64)
    monkeypatch.setattr(
        benchmark_actions,
        "run_reference_check",
        lambda *_args, **_kwargs: REFERENCE,
    )
    monkeypatch.setattr(benchmark_actions, "select_guest_cpus", lambda: [0, 2])
    monkeypatch.setattr(benchmark_actions, "reserve_socket_capacity", lambda: SOCKET_CAPACITY)
    monkeypatch.setattr(benchmark_actions, "stage_inputs", staged_inputs)
    monkeypatch.setattr(
        benchmark_actions, "host_inventory", lambda _path, cpus, **kwargs: {"cpu_ids": cpus}
    )
    return values


def staged_inputs(runner, profiles, identity):
    stage = runner / "benchmark-stage"
    stage.mkdir()
    return {
        "identity": identity,
        "profiles": profiles,
        "order_seed": "f" * 32,
        "seeds": {s: "a" * 32 for s in SCENARIOS},
        "phase": {"start": {"monotonic_ns": int(monotonic() * 1e9)}, "end": {}},
    }


def staged_runner(runner):
    inputs = runner / "benchmark-input-bundles"
    inputs.mkdir()
    write_json(inputs / "temurin-release.json", {"build": "27.0.2+1"})
    return runner / "benchmark-evidence/cycle"


def test_route_sizing_produces_one_continuous_demand_per_workload():
    workloads = benchmark_actions.continuous_workloads(REFERENCE, [0, 2], SOCKET_CAPACITY)
    assert set(workloads) == set(SCENARIOS)
    assert workloads["health"]["concurrency"] == 7419
    assert workloads["download"]["concurrency"] == 30
    assert workloads["upload"]["concurrency"] == 52
    loopback = {**REFERENCE, "small": [100_000] * 5}
    assert (
        benchmark_actions.continuous_workloads(loopback, [0, 2], SOCKET_CAPACITY)["upload"][
            "concurrency"
        ]
        == 9
    )
    with pytest.raises(ValueError, match="verified reference route"):
        benchmark_actions.continuous_workloads(
            {"small": REFERENCE["small"]}, [0, 2], SOCKET_CAPACITY
        )


def test_reference_failure_retains_the_attempt_without_launching_workers(
    runner, tmp_path, monkeypatch
):
    def reference(*_args, **_kwargs):
        raise TimeoutError("reference did not complete")

    monkeypatch.setattr(benchmark_actions, "run_reference_check", reference)
    results = staged_runner(tmp_path)
    with pytest.raises(TimeoutError):
        benchmark_actions.run_cycle(runner, results=results, checkpoint=None)
    cohort = read_json(results / "cohort.json")
    assert cohort["launches"] == []
    assert cohort["failure"] == {"type": "TimeoutError", "stage": "setup"}
    assert cohort["phases"]["reference_before"]["end"]
    assert "concurrency" not in cohort["load_profiles"]["health"]


@pytest.mark.parametrize(
    ("failed_launch", "unsafe_control"),
    [(None, False), (0, False), (2, False), (4, False), (0, True)],
)
def test_one_runner_starts_fresh_processes_from_one_build_and_checkpoints_each(
    runner, tmp_path, monkeypatch, failed_launch, unsafe_control
):
    from harness import cycle_measure

    builds = {}
    observed = []

    @contextmanager
    def prepare(profile, candidate, directory, metadata, *, ssh_config):
        assert metadata["candidate"]["bytes"] == 50
        assert directory == tmp_path / "benchmark-input-bundles"
        adapters = [benchmark_actions.Adapter("python", "aiohttp-control"), candidate]
        assert isinstance(profile, TargetProfile)
        assert profile.ssh_destination == "user@target.example.test"
        assert not ssh_config.is_relative_to(tmp_path / "benchmark-evidence")
        assert (ssh_config.parent / "target.key").stat().st_mode & 0o777 == 0o600
        assert (ssh_config.parent / "known_hosts").read_text() == "known-host-key\n"
        for a in adapters:
            builds[f"{a.language}/{a.name}"] = {
                "build_sha256": "a" * 64,
                "dependencies_sha256": "d" * 64,
                "build_id": "private",
                "bundle_sha256": "c" * 64,
                "bundle_bytes": 50,
            }
        yield builds

    def measure(
        adapter,
        work,
        profile,
        stage,
        build,
        n,
        order,
        *,
        ssh_config,
        generator_host,
        evidence_markers,
    ):
        assert ssh_config.is_file()
        assert b"target.example.test" in evidence_markers
        assert set(order) == set(SCENARIOS)
        assert build is builds[f"{adapter.language}/{adapter.name}"]
        assert generator_host["cpu_ids"] == [0, 2]
        assert generator_host["allocations"]["health"] == "health"
        observed.append((adapter.name, n))
        if n == failed_launch == 4:
            raise TimeoutError("private diagnostic")
        if n == failed_launch:
            (work / "evidence").mkdir()
            write_json(
                work / "evidence/launch.json",
                {"failure": {"type": "TimeoutError", "stage": "health" if n == 0 else "session"}},
            )
        (work / "evidence.tar.gz").write_bytes(b"synthetic archive")
        (work / "evidence.tar.gz.sha256").write_text("checksum")
        return int(n == failed_launch)

    def reference(target, *, environment):
        assert not any(key.startswith("ACTIONS_") or "PRIVATE_KEY" in key for key in environment)
        assert target.is_file()
        return REFERENCE

    monkeypatch.setattr(benchmark_actions, "prepared_target_builds", prepare)
    monkeypatch.setattr(cycle_measure, "measure_launch", measure)
    monkeypatch.setattr(benchmark_actions, "run_reference_check", reference)
    results = staged_runner(tmp_path)
    uploads = []

    def checkpoint(root, folder, cohort, markers):
        assert markers
        assert root == results
        assert read_json(root / "cohort.json")["launches"] == cohort["launches"]
        if unsafe_control and folder.name == "control":
            raise benchmark_hosting.UnsafeCheckpoint("Private connection information")
        assert folder is None or sorted(p.name for p in folder.iterdir()) == [
            "evidence.tar.gz",
            "evidence.tar.gz.sha256",
        ]
        uploads.append(folder.name if folder else "manifest")

    if failed_launch == 4:
        with pytest.raises(TimeoutError):
            benchmark_actions.run_cycle(runner, results=results, checkpoint=checkpoint)
        last = read_json(results / "cohort.json")["launches"][-1]
        assert last["launch"] == 4
        assert last["failure"] == {"type": "TimeoutError", "stage": "launch"}
        assert "launch-4" not in uploads
        return
    assert benchmark_actions.run_cycle(runner, results=results, checkpoint=checkpoint) == int(
        failed_launch is not None
    )
    last = failed_launch or 6
    assert observed == [("aiohttp-control", 0), *(("javalin", i) for i in range(1, last + 1))]
    assert uploads == [
        *([] if unsafe_control else ["control"]),
        *(f"launch-{i}" for i in range(1, last + 1)),
    ]
    cohort = read_json(results / "cohort.json")
    if unsafe_control:
        assert cohort["launches"][0]["failure"] == {"type": "ValueError", "stage": "checkpoint"}
        assert not (results / "control").exists()
    assert cohort["target_contract_version"] == 6
    assert cohort["load_profiles"]["health"]["concurrency"] == 7419
    assert (
        cohort["phases"]["reference_before"]["end"]["monotonic_ns"]
        <= cohort["phases"]["stage"]["start"]["monotonic_ns"]
    )
    if failed_launch:
        assert cohort["launches"][-1]["failure"] == {"type": "TimeoutError", "stage": "session"}
    assert cohort["conformance_bundle"]["bytes"] == 50
    assert cohort["prepared_builds"]["java/javalin"]["bundle_sha256"] == "c" * 64
    assert set(cohort["reference_path"]) == {"before", "after"}
    assert cohort["harness_revision"] == "f" * 64
    assert "private" not in json.dumps(cohort)
    assert all(
        row["order"] == benchmark_actions.cycle_order(cohort["order_seed"], row["launch"])
        for row in cohort["launches"]
    )
    assert all(set(span) == {"start", "end"} for span in cohort["phases"].values())


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("GITHUB_REF", "refs/heads/develop"),
        ("GITHUB_REF", "refs/heads/Main"),
        ("GITHUB_REF", "refs/tags/main"),
        ("GITHUB_EVENT_NAME", "push"),
    ],
)
def test_dispatch_requires_reviewed_main(runner, key, value):
    runner[key] = value
    with pytest.raises(ValueError, match="Dispatch the benchmark manually"):
        benchmark_actions.run_cycle(runner, results=None, checkpoint=None)


@pytest.mark.parametrize(
    "key",
    [
        "BENCHMARK_SSH_DESTINATION",
        "BENCHMARK_ENDPOINT",
        "BENCHMARK_SSH_PRIVATE_KEY",
        "BENCHMARK_SSH_HOST_KEYS",
    ],
)
def test_connection_credentials_are_required(runner, tmp_path, key):
    runner[key] = ""
    with pytest.raises(ValueError, match=key):
        benchmark_hosting.configure_target(runner, tmp_path, runner["GITHUB_SHA"])


def test_target_revision_and_private_endpoint_validation(runner, tmp_path):
    connection = runner.copy()
    with pytest.raises(ValueError, match="target revision must match"):
        benchmark_hosting.configure_target(connection, tmp_path, "b" * 40)
    (tmp_path / "target.json").unlink()
    runner["BENCHMARK_ENDPOINT"] = "http://secret-host：8080"
    with pytest.raises(ValueError, match="benchmark_endpoint") as error:
        benchmark_hosting.configure_target(runner, tmp_path, runner["GITHUB_SHA"])
    assert "secret-host" not in str(error.value)


@pytest.mark.parametrize(("core_ids", "expected"), [([0, 0, 1, 1], [2, 1]), ([0, 1, 0, 1], [1, 2])])
def test_core_budget_resolves_distinct_cores_on_the_actual_runner(monkeypatch, core_ids, expected):
    topology = {
        cpu: {"physical_package_id": 0, "core_id": core} for cpu, core in enumerate(core_ids)
    }
    monkeypatch.setattr(host_inventory.os, "sched_getaffinity", lambda _: set(topology))
    monkeypatch.setattr(
        host_inventory, "cpu_topology", lambda cpus: {cpu: topology[cpu] for cpu in cpus}
    )
    assert host_inventory.select_guest_cpus() == expected


def test_managed_run_strips_credentials_and_audits_fallback_manifest(runner, tmp_path, monkeypatch):
    import tarfile

    from harness.runtime import sha256_file

    source = tmp_path / "benchmark-input-bundles"
    source.mkdir()
    metadata = json.loads(runner["BENCHMARK_BUNDLE_METADATA"])
    for role in ("control", "candidate"):
        path = source / f"{role}.tar.gz"
        with tarfile.open(path, "w:gz"):
            pass
        metadata[role] = {"sha256": sha256_file(path), "bytes": path.stat().st_size}
    runner["BENCHMARK_BUNDLE_METADATA"] = json.dumps(metadata)
    uploaded = []

    def upload(cmd, *, env, check, timeout):
        assert check
        assert timeout > 0
        assert env["ACTIONS_RUNTIME_TOKEN"] == "fixture-token"
        assert "BENCHMARK_SSH_PRIVATE_KEY" not in env
        name, directory, *files = cmd[2:]
        assert name == "benchmark-bundles-2"
        assert directory == tmp_path / "benchmark-audited-bundles"
        uploaded.extend(file.name for file in files if file.is_file())

    monkeypatch.setattr(benchmark_hosting.subprocess, "run", upload)

    settings = {
        "BENCHMARK_ENDPOINT": "http://192.0.2.10:8080",
        "BENCHMARK_SSH_DESTINATION": "bench@192.0.2.10",
        "BENCHMARK_SSH_PRIVATE_KEY": "ephemeral-example-private-key",
    }
    write_json(tmp_path / CONNECTION_FILE, settings)
    runner.update(
        BENCHMARK_MANAGED_TARGET="true",
        ACTIONS_RUNTIME_TOKEN="fixture-token",
        ACTIONS_RESULTS_URL="https://fixture",
        GITHUB_OUTPUT=str(tmp_path / "outputs"),
    )

    def controller(env, *, results, checkpoint, budget):
        assert uploaded == ["candidate.tar.gz", "control.tar.gz"]
        assert callable(checkpoint)
        assert callable(budget)
        assert "ACTIONS_RUNTIME_TOKEN" not in env
        assert "ACTIONS_RUNTIME_TOKEN" not in runner
        assert "BENCHMARK_SSH_PRIVATE_KEY" not in runner
        assert env["BENCHMARK_ENDPOINT"] == settings["BENCHMARK_ENDPOINT"]
        results.mkdir(parents=True)
        write_json(results / "generator-host.json", {})
        write_json(results / "cohort.json", settings["BENCHMARK_SSH_DESTINATION"])
        return 0

    assert benchmark_hosting.run_action("run", runner, controller) == 0
    with pytest.raises(ValueError, match="private connection"):
        benchmark_hosting.run_action("audit", runner, controller)
    write_json(tmp_path / "benchmark-evidence/cycle/cohort.json", {})
    benchmark_hosting.run_action("audit", runner, controller)
    assert (tmp_path / "outputs").read_text() == "ready=true\n"


def test_budget_reserves_remaining_launches_and_final_environment_check(monkeypatch):
    durations = [70, 110, 215, 110, 110, 215, 110]
    now = 0
    monkeypatch.setattr(benchmark_hosting, "monotonic", lambda: now)
    with pytest.raises(ValueError, match="target lease"):
        benchmark_hosting.budget_launches(durations, SimpleNamespace(lease_seconds=300), now)
    job = benchmark_hosting.budget_launches(durations, SimpleNamespace(lease_seconds=900), now)
    now = 1700
    with pytest.raises(TimeoutError, match="remaining launches"):
        job.check(2)
    job.check(6)
    # Window seconds alone still fit, but the launch cannot be checkpointed.
    now = 2200
    with pytest.raises(TimeoutError, match="remaining launches"):
        job.check(6)


def test_audited_checkpoint_removes_evidence_only_after_upload(tmp_path, monkeypatch):
    import tarfile
    from subprocess import CalledProcessError

    output = tmp_path / "launch-1"
    output.mkdir()
    source = tmp_path / "example"
    source.write_text("completed")
    for name in ("cohort.json", "generator-host.json"):
        write_json(tmp_path / name, {})
    with tarfile.open(output / "evidence.tar.gz", "w:gz") as archive:
        archive.add(source, arcname="example")
    (output / "evidence.tar.gz.sha256").write_text("checksum")
    calls = []

    def upload(cmd, *, check, timeout, env):
        assert check
        assert timeout > 0
        assert env["ACTIONS_RUNTIME_TOKEN"] == "fixture"
        calls.append(cmd)
        if len(calls) == 1:
            raise CalledProcessError(1, cmd)

    monkeypatch.setattr(benchmark_hosting.subprocess, "run", upload)
    args = (tmp_path, output, {"github_run_attempt": "1"})
    creds = {"ACTIONS_RUNTIME_TOKEN": "fixture"}
    with pytest.raises(ValueError, match="private connection"):
        benchmark_hosting.checkpoint_launch(*args, (b"completed",), creds)
    with pytest.raises(CalledProcessError):
        benchmark_hosting.checkpoint_launch(*args, (b"SECRET",), creds)
    assert output.exists()
    benchmark_hosting.checkpoint_launch(*args, (b"SECRET",), creds)
    assert calls[-1][2:] == [
        "benchmark-cycle-1-launch-1",
        tmp_path,
        tmp_path / "cohort.json",
        tmp_path / "generator-host.json",
        output / "evidence.tar.gz",
        output / "evidence.tar.gz.sha256",
    ]
    assert not output.exists()


def test_reference_deadline_includes_stalled_ssh_setup(tmp_path, runner, monkeypatch):
    profile = tmp_path / "target.json"
    profile.write_text(runner["BENCHMARK_TARGET_PROFILE"])
    connected = tmp_path / "connected"
    ssh = tmp_path / "ssh"
    ssh.write_text("""#!/bin/sh
trap '' TERM
echo $$ > "$CONNECTED"
exec sleep 20
""")
    ssh.chmod(0o700)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "CONNECTED": str(connected)}
    monkeypatch.setattr(benchmark_hosting, "REFERENCE_BUDGET", 3)
    with pytest.raises(TimeoutError, match="reference"):
        benchmark_hosting.run_reference_check(profile, environment=env)
    stat = Path("/proc") / connected.read_text().strip() / "stat"
    deadline = monotonic() + 1
    while stat.exists() and monotonic() < deadline:
        try:
            if stat.read_text().split()[2] == "Z":
                break
        except FileNotFoundError:
            break
        sleep(0.01)
    else:
        assert not stat.exists(), "Reference check left the SSH child running"


def test_shared_deadline_stops_the_command_and_its_detached_workers(tmp_path):
    pid_file = tmp_path / "worker.pid"
    script = """
import os, subprocess, sys
from pathlib import Path
from time import sleep
worker = subprocess.Popen([sys.executable, "-c", "from time import sleep; sleep(30)"],
                          start_new_session=True)
Path(sys.argv[1]).write_text(str(worker.pid))
sleep(30)
"""
    # Substitute a slow provisioner while running the production preparation script.
    driver = tmp_path / "python"
    driver.write_text(
        f"#!{sys.executable}\n"
        + script.replace("Path(sys.argv[1])", "Path(os.environ['TEST_WORKER_PID'])")
    )
    driver.chmod(0o700)
    command = [sys.executable, "-B", "-m", "harness.benchmark_hosting", "prepare"]
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "BENCHMARK_TARGET_MODE": "disposable",
        "TEST_WORKER_PID": str(pid_file),
        "BENCHMARK_STARTED": str(monotonic() - 2399),
    }
    result = subprocess.run(command, env=env, capture_output=True, timeout=5)
    assert result.returncode == 124, result.stderr
    assert not Path(f"/proc/{pid_file.read_text()}").exists()

    # The next step inherits the original clock and cannot start another worker.
    pid_file.unlink()
    result = subprocess.run(command, env=env, capture_output=True, timeout=5)
    assert result.returncode == 124, result.stderr
    assert not pid_file.exists()


def test_checkpointing_action_uses_the_same_deadline(tmp_path):
    runner = {
        **os.environ,
        "BENCHMARK_PYTHON": sys.executable,
        "BENCHMARK_STARTED": str(monotonic() - 2401),
        "RUNNER_TEMP": str(tmp_path),
    }
    result = subprocess.run(
        ["node", ".github/benchmark-artifacts/run.cjs"], env=runner, capture_output=True, timeout=5
    )
    assert result.returncode == 124, result.stderr


def test_interrupted_manifest_write_preserves_the_auditable_checkpoint(
    runner, tmp_path, monkeypatch
):
    results = staged_runner(tmp_path)
    manifest = results / "cohort.json"
    write_text = Path.write_text

    def interrupt_update(path, data, **kwargs):
        if path.parent == results and manifest.exists() and read_json(manifest)["reference_path"]:
            write_text(path, data[:4], **kwargs)
            raise KeyboardInterrupt
        return write_text(path, data, **kwargs)

    monkeypatch.setattr(
        benchmark_actions, "prepared_target_builds", lambda *a, **k: nullcontext({})
    )
    monkeypatch.setattr(Path, "write_text", interrupt_update)
    environment = runner.copy()
    with pytest.raises(KeyboardInterrupt):
        benchmark_actions.run_cycle(environment, results=results, checkpoint=lambda *args: None)

    assert read_json(manifest)["reference_path"] == {"before": REFERENCE}
    runner["GITHUB_OUTPUT"] = str(tmp_path / "outputs")
    benchmark_hosting.run_action("audit", runner, None)
    assert (tmp_path / "outputs").read_text() == "ready=true\n"


def test_supervisor_accepts_only_named_workflow_phases():
    result = subprocess.run(
        [sys.executable, "-B", "-m", "harness.benchmark_hosting", "unexpected"],
        env={**os.environ, "BENCHMARK_STARTED": str(monotonic())},
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode != 0
    assert "Expected prepare or measure" in result.stderr


def test_launch_checkpoint_deadline_includes_slow_evidence_audit(tmp_path, monkeypatch):
    monkeypatch.setattr(benchmark_hosting, "CHECKPOINT_TIMEOUT", 0.05)
    monkeypatch.setattr(benchmark_hosting, "audit_evidence", lambda *_: sleep(0.2))
    monkeypatch.setattr(
        benchmark_hosting.subprocess, "run", lambda *a, **k: pytest.fail("uploaded after deadline")
    )
    with pytest.raises(TimeoutError, match="checkpoint"):
        benchmark_hosting.checkpoint_launch(tmp_path, None, {"github_run_attempt": "1"}, (), {})
