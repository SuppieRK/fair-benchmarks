"""Verify the Actions cohort plumbing without launching a benchmark."""

import json
import os
from pathlib import Path
from time import monotonic, sleep
from types import SimpleNamespace

import pytest

from harness import benchmark_actions, benchmark_hosting, host_inventory
from harness.benchmark_hosting import CONNECTION_FILE
from harness.remote_target import TargetProfile
from harness.runtime import read_json
from harness.verify import SCENARIOS

PROFILE = {
    "load_cpus": [0, 2],
    "seconds": 30,
    "warmup_seconds": 15,
    "concurrency": 32,
    "repeat": 2,
    "fixture_rate": 2500,
    "launches": 2,
}


@pytest.fixture
def runner(tmp_path, monkeypatch):
    values = {
        "GITHUB_ACTIONS": "true",
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REF": "refs/heads/main",
        "BENCHMARK_RUNNER_ENVIRONMENT": "github-hosted",
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_SHA": "a" * 40,
        "GITHUB_RUN_ID": "10",
        "GITHUB_RUN_ATTEMPT": "2",
        "BENCHMARK_SCENARIO": "health",
        "BENCHMARK_SERVER": "java/javalin",
        "BENCHMARK_LOAD_PROFILES": json.dumps({scenario: PROFILE for scenario in SCENARIOS}),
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
        "BENCHMARK_SSH_DESTINATION": "user@target",
        "BENCHMARK_ENDPOINT": "http://target:8080",
        "BENCHMARK_SSH_PRIVATE_KEY": "test-private-key",
        "BENCHMARK_SSH_HOST_KEYS": "known-host-key",
    }
    monkeypatch.setattr(benchmark_actions, "measurement_revision", lambda revision: "f" * 64)
    monkeypatch.setattr(
        benchmark_actions,
        "run_reference_check",
        lambda *_args, **_kwargs: {"small": [1] * 5, "bulk": [2] * 5},
    )
    monkeypatch.setattr(benchmark_actions, "check_cpu_cores", lambda cpus: None)
    monkeypatch.setattr(
        benchmark_actions, "host_inventory", lambda _path, cpus, **kwargs: {"cpu_ids": cpus}
    )
    return values


@pytest.mark.parametrize("nested_results", (False, True))
def test_scenario_runs_selected_server_with_one_profile_and_no_credentials_in_environment(
    runner, tmp_path, monkeypatch, nested_results
):
    calls = []

    def benchmark(command, *, env, stdout, stderr, check):
        calls.append((command, env))
        assert not check
        assert stderr == benchmark_actions.subprocess.STDOUT
        stdout.write(b"synthetic benchmark log\n")
        assert {
            "BENCHMARK_TARGET_PROFILE",
            "BENCHMARK_SSH_DESTINATION",
            "BENCHMARK_ENDPOINT",
            "BENCHMARK_SSH_PRIVATE_KEY",
            "BENCHMARK_SSH_HOST_KEYS",
        }.isdisjoint(env)
        config = Path(env["BENCHMARK_SSH_CONFIG"])
        assert (config.parent / "target.key").stat().st_mode & 0o777 == 0o600
        assert (config.parent / "known_hosts").read_text() == "known-host-key\n"
        assert not config.is_relative_to(tmp_path / "benchmark-evidence")
        target_file = Path(command[command.index("--target-profile") + 1])
        assert target_file.stat().st_mode & 0o777 == 0o600
        assert not target_file.is_relative_to(tmp_path / "benchmark-evidence")
        target = TargetProfile.read(target_file)
        assert target.ssh_destination == "user@target"
        assert target.benchmark_endpoint == "http://target:8080"
        monkeypatch.setenv("BENCHMARK_SSH_CONFIG", str(config))
        assert target.command()[2:4] == ["-F", str(config)]
        return SimpleNamespace(returncode=1 if len(calls) == 2 else 0)

    monkeypatch.setattr(benchmark_actions.subprocess, "run", benchmark)
    monkeypatch.setattr(benchmark_actions, "install_generator", lambda *_: {"PILOT_ZRK": "/zrk"})
    evidence = tmp_path / "benchmark-evidence"
    if nested_results:
        evidence /= "health"
    checkpoints = []

    def checkpoint(results, output, cohort, markers):
        assert results == evidence
        assert read_json(results / "cohort.json") == cohort
        assert markers
        checkpoints.append(output.name)

    assert benchmark_actions.run_cohort(runner, results=evidence, checkpoint=checkpoint) == 1
    assert checkpoints == ["anchor-before", "launch-1", "launch-2", "anchor-after"]
    cohort = read_json(evidence / "cohort.json")
    assert cohort["revision"] == "a" * 40
    assert read_json(evidence / "generator-host.json")["cpu_ids"] == [0, 2]
    assert cohort["load_profile"] == PROFILE
    assert [
        cmd[cmd.index("--probe-order") + 1] if "--probe-order" in cmd else None for cmd, _ in calls
    ] == [None, "baseline-first", "probe-first", None]
    assert [cmd[cmd.index("--adapter") + 1] for cmd, _ in calls] == [
        "aiohttp-control",
        "javalin",
        "javalin",
        "aiohttp-control",
    ]
    assert {env["BENCH_HEALTH_SEED"] for _, env in calls} == {cohort["seed"]}
    assert cohort["anchor_exit_codes"] == {"before": 0, "after": 0}
    assert cohort["adapters"] == [{"language": "java", "adapter": "javalin"}]
    assert cohort["rounds"] == [cohort["adapters"]] * 2
    assert cohort["harness_revision"] == "f" * 64
    assert [outcome["exit_code"] for outcome in cohort["outcomes"]] == [1, 0]
    for (command, env), outcome in zip(calls[1:-1], cohort["outcomes"], strict=True):
        assert command[2:5] == ["-m", "harness", "run"]
        assert command[command.index("--adapter") + 1] == outcome["adapter"]
        assert command[command.index("--load-cpus") + 1] == "0,2"
        assert env["BENCH_HEALTH_SEED"] == cohort["seed"]
        assert not Path(env["BENCHMARK_SSH_CONFIG"]).exists()
        log = (
            evidence
            / f"launch-{outcome['launch']}"
            / f"{outcome['language']}-{outcome['adapter']}.log"
        )
        assert log.read_text() == "synthetic benchmark log\n"


def test_target_revision_must_match_dispatch_before_tool_setup(runner, monkeypatch):
    def unexpected(*args):
        pytest.fail("A mismatched revision started setup")

    runner["GITHUB_SHA"] = "b" * 40
    monkeypatch.setattr(benchmark_actions, "install_generator", unexpected)
    with pytest.raises(ValueError, match="target revision must match"):
        benchmark_actions.run_cohort(runner)


def test_scenario_audit_uses_the_disposable_connection_and_checks_only_its_cohort(
    runner, tmp_path, monkeypatch
):
    settings = {
        "BENCHMARK_ENDPOINT": "http://192.0.2.10:8080",
        "BENCHMARK_SSH_DESTINATION": "bench@192.0.2.10",
        "BENCHMARK_SSH_PRIVATE_KEY": "ephemeral-example-private-key",
    }
    (tmp_path / CONNECTION_FILE).write_text(json.dumps(settings))
    runner["BENCHMARK_MANAGED_TARGET"] = "true"
    runner["ACTIONS_RUNTIME_TOKEN"] = "fixture-token"
    runner["ACTIONS_RESULTS_URL"] = "https://fixture"

    def cohort(env, *, results, checkpoint, budget):
        assert callable(budget)
        assert callable(checkpoint)
        assert "ACTIONS_RUNTIME_TOKEN" not in env
        assert "ACTIONS_RUNTIME_TOKEN" not in runner
        assert env["BENCHMARK_ENDPOINT"] == settings["BENCHMARK_ENDPOINT"]
        assert "BENCHMARK_SSH_PRIVATE_KEY" not in runner
        results.mkdir(parents=True)
        (results / "generator.log").write_text(settings["BENCHMARK_ENDPOINT"])
        return 0

    assert benchmark_hosting.run_action("run", runner, cohort) == 0
    with pytest.raises(ValueError, match="private connection"):
        benchmark_hosting.run_action("audit", runner, cohort)
    runner["BENCHMARK_SCENARIO"] = "json"
    assert benchmark_hosting.run_action("audit", runner, cohort) == 0


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("GITHUB_REF", "refs/heads/develop"),
        ("GITHUB_REF", "refs/heads/Main"),
        ("GITHUB_REF", "refs/tags/main"),
        ("GITHUB_EVENT_NAME", "push"),
    ],
)
def test_cohort_requires_manual_dispatch_on_exact_main(runner, tmp_path, name, value):
    runner[name] = value
    with pytest.raises(ValueError, match="Dispatch the benchmark manually from refs/heads/main"):
        benchmark_actions.run_cohort(runner)
    assert not (tmp_path / "benchmark-evidence").exists()


@pytest.mark.parametrize(
    "name",
    [
        "BENCHMARK_SSH_DESTINATION",
        "BENCHMARK_ENDPOINT",
        "BENCHMARK_SSH_PRIVATE_KEY",
        "BENCHMARK_SSH_HOST_KEYS",
    ],
)
def test_cohort_requires_each_connection_secret(runner, tmp_path, name):
    runner[name] = ""
    with pytest.raises(ValueError, match=f"Configure {name} in the benchmark-handoff environment"):
        benchmark_actions.run_cohort(runner)
    assert not (tmp_path / "benchmark-evidence").exists()


def test_invalid_secret_endpoint_error_omits_the_supplied_host(runner):
    runner["BENCHMARK_ENDPOINT"] = "http://secret-host：8080"
    with pytest.raises(ValueError, match="benchmark_endpoint") as error:
        benchmark_actions.run_cohort(runner)
    assert "secret-host" not in str(error.value)


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("load_cpus", [0, 0]),
        ("load_cores", 2),
        ("concurrency", True),
        ("seconds", 29),
        ("warmup_seconds", 14),
        ("minimum_target_busy", 0),
        ("minimum_target_busy", True),
        ("minimum_target_busy", 1.0),
        ("minimum_target_busy", 1.01),
    ],
)
def test_invalid_profile_cannot_start_a_cohort(runner, setting, value):
    profiles = json.loads(runner["BENCHMARK_LOAD_PROFILES"])
    profiles["health"][setting] = value
    with pytest.raises(ValueError):
        benchmark_actions.profile_arguments("health", json.dumps(profiles))


@pytest.mark.parametrize(("core_ids", "expected"), [([0, 0, 1, 1], [2, 1]), ([0, 1, 0, 1], [1, 2])])
def test_core_budget_resolves_distinct_cores_on_the_actual_runner(
    runner, monkeypatch, core_ids, expected
):
    topology = {
        cpu: {"physical_package_id": 0, "core_id": core} for cpu, core in enumerate(core_ids)
    }
    monkeypatch.setattr(host_inventory.os, "sched_getaffinity", lambda _: set(topology))
    monkeypatch.setattr(
        host_inventory, "cpu_topology", lambda cpus: {cpu: topology[cpu] for cpu in cpus}
    )
    profiles = json.loads(runner["BENCHMARK_LOAD_PROFILES"])
    profiles["health"].pop("load_cpus")
    profiles["health"]["load_cores"] = 2
    resolved, arguments = benchmark_actions.profile_arguments("health", json.dumps(profiles))

    assert resolved["load_cpus"] == expected
    assert "load_cores" not in resolved
    assert arguments[:2] == ["--load-cpus", ",".join(map(str, expected))]


def test_core_budget_rejects_insufficient_guest_cores(runner, monkeypatch):
    topology = {
        0: {"physical_package_id": 0, "core_id": 0},
        2: {"physical_package_id": 0, "core_id": 0},
    }
    monkeypatch.setattr(host_inventory.os, "sched_getaffinity", lambda _: set(topology))
    monkeypatch.setattr(host_inventory, "cpu_topology", lambda _: topology)
    profiles = json.loads(runner["BENCHMARK_LOAD_PROFILES"])
    profiles["health"].pop("load_cpus")
    profiles["health"]["load_cores"] = 2
    with pytest.raises(ValueError, match="only 1 distinct guest core"):
        benchmark_actions.profile_arguments("health", json.dumps(profiles))


def test_runner_inventory_survives_generator_setup_failure(runner, tmp_path, monkeypatch):
    def failed(*args):
        raise ValueError("fixture build failure")

    monkeypatch.setattr(benchmark_actions, "install_generator", failed)
    with pytest.raises(ValueError, match="fixture build failure"):
        benchmark_actions.run_cohort(runner)
    assert (tmp_path / "benchmark-evidence/generator-host.json").is_file()


def test_rejects_profiles_that_cannot_finish_before_target_lease(runner, monkeypatch):
    runner["BENCHMARK_LOAD_PROFILES"] = json.dumps(
        {scenario: {**PROFILE, "repeat": 80} for scenario in SCENARIOS}
    )
    monkeypatch.setattr(
        benchmark_actions, "install_generator", lambda *_: pytest.fail("Started tool setup")
    )
    with pytest.raises(ValueError, match="target lease"):
        benchmark_actions.run_cohort(runner)


def test_checkpoint_only_releases_disk_after_audited_evidence_is_uploaded(tmp_path, monkeypatch):
    output = tmp_path / "launch-1"
    output.mkdir()
    log = output / "java-javalin.log"
    log.write_text("completed")
    for name in ("cohort.json", "generator-host.json"):
        (tmp_path / name).write_text("{}")
    uploads = []

    def upload(command, *, check, timeout, env):
        assert check
        assert timeout > 0
        assert env["ACTIONS_RUNTIME_TOKEN"] == "fixture-token"
        assert log.is_file()
        uploads.append(command[2:])

    monkeypatch.setattr(benchmark_hosting.subprocess, "run", upload)
    cohort = {"scenario": "health", "github_run_attempt": "1"}
    credentials = {"ACTIONS_RUNTIME_TOKEN": "fixture-token"}
    with pytest.raises(ValueError, match="private connection"):
        benchmark_hosting.checkpoint_launch(tmp_path, output, cohort, (b"completed",), credentials)
    assert log.exists()
    assert not uploads
    benchmark_hosting.checkpoint_launch(tmp_path, output, cohort, (b"secret",), credentials)
    assert uploads == [
        [
            "benchmark-health-1-launch-1",
            tmp_path,
            tmp_path / "cohort.json",
            tmp_path / "generator-host.json",
            log,
        ]
    ]
    assert not output.exists()


def test_slow_control_is_reserved_before_starting_a_candidate(monkeypatch):
    now = 0
    monkeypatch.setattr(benchmark_hosting, "monotonic", lambda: now)
    budget = benchmark_hosting.budget_launches(PROFILE, SimpleNamespace(lease_seconds=900), now)
    with budget.launch(anchor=True):
        now = benchmark_hosting.COHORT_BUDGET // 2
    with pytest.raises(TimeoutError, match="another launch"), budget.launch(anchor=False):
        pytest.fail("Started a candidate without reserving the observed control time")

    # A slow opening control reserves time while scheduling candidates. Once the final
    # control is due, try it if the original launch estimate and final path check still fit.
    now = benchmark_hosting.COHORT_BUDGET - 600
    with budget.launch(anchor=True):
        pass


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
