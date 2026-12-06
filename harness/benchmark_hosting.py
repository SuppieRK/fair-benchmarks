"""External target configuration, Actions job budgets and evidence checkpoints."""

import json
import os
import shutil
import signal
import subprocess
import sys
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from time import monotonic

from harness.evidence_audit import audit_evidence, secret_markers
from harness.remote_target import TargetProfile
from harness.runtime import ROOT, read_json, write_json
from harness.verify import SCENARIOS

REFERENCE_BUDGET = 120
CHECKPOINT_TIMEOUT = 240
COHORT_BUDGET = 170 * 60

COHORT_FILE = "cohort.json"
GENERATOR_INVENTORY = "generator-host.json"
ARTIFACT_CREDENTIALS = ("ACTIONS_RUNTIME_TOKEN", "ACTIONS_RUNTIME_URL", "ACTIONS_RESULTS_URL")
CONNECTION_FILE = "benchmark-connection.json"


def ssh_config(directory, key, host_keys):
    identity = directory / "target.key"
    identity.touch(mode=0o600, exist_ok=False)
    identity.write_text(key.rstrip() + "\n", encoding="utf-8")
    known_hosts = directory / "known_hosts"
    known_hosts.write_text(host_keys.rstrip() + "\n", encoding="utf-8")
    path = directory / "ssh_config"
    path.write_text(
        f"Host *\n"
        f"    IdentityFile {json.dumps(str(identity))}\n"
        f"    UserKnownHostsFile {json.dumps(str(known_hosts))}\n"
        "    IdentitiesOnly yes\n"
        "    GlobalKnownHostsFile none\n",
        encoding="utf-8",
    )
    return path


def connection_secret(environment, name):
    value = environment.pop(name, "")
    if not value.strip():
        raise ValueError(f"Configure {name} in the benchmark-handoff environment")
    return value


def target_settings(environment):
    try:
        settings = json.loads(environment.pop("BENCHMARK_TARGET_PROFILE", ""))
    except json.JSONDecodeError:
        settings = None
    if not isinstance(settings, dict):
        raise ValueError("Set the BENCHMARK_TARGET_PROFILE repository variable to a JSON object")
    return {
        **settings,
        "ssh_destination": connection_secret(environment, "BENCHMARK_SSH_DESTINATION").strip(),
        "benchmark_endpoint": connection_secret(environment, "BENCHMARK_ENDPOINT").strip(),
    }


def connection_settings(environment, runner):
    settings = dict(environment)
    if settings.pop("BENCHMARK_MANAGED_TARGET", "") == "true":
        settings.update(read_json(runner / CONNECTION_FILE))
    return settings


def configure_target(environment, directory, revision):
    connection = dict(environment)
    target = target_settings(environment)
    key = connection_secret(environment, "BENCHMARK_SSH_PRIVATE_KEY")
    host_keys = connection_secret(environment, "BENCHMARK_SSH_HOST_KEYS")
    target_file = directory / "target.json"
    target_file.touch(mode=0o600, exist_ok=False)
    write_json(target_file, target)
    profile = TargetProfile.read(target_file)
    if profile.revision != revision:
        raise ValueError("Benchmark target revision must match the reviewed Actions revision")
    return profile, target_file, ssh_config(directory, key, host_keys), secret_markers(connection)


def checkpoint_launch(results, output, cohort, markers, credentials):
    files = [results / COHORT_FILE, results / GENERATOR_INVENTORY]
    files.extend(sorted(output.glob("*.log")))
    for name in ("evidence.tar.gz", "evidence.tar.gz.sha256"):
        files.extend(sorted(output.glob(f"*/{name}")))
    audit_evidence(output, markers)
    audit_evidence(results / COHORT_FILE, markers)
    audit_evidence(results / GENERATOR_INVENTORY, markers)
    artifact = f"benchmark-{cohort['scenario']}-{cohort['github_run_attempt']}-{output.name}"
    subprocess.run(
        [
            "node",
            ROOT / ".github/benchmark-artifacts/upload.mjs",
            artifact,
            results,
            *files,
        ],
        check=True,
        timeout=CHECKPOINT_TIMEOUT,
        env={**os.environ, **credentials},
    )
    shutil.rmtree(output)


def run_reference_check(target_file, *, environment):
    # Bound the whole process group, including ssh, HTTP workers and their shutdown.
    with subprocess.Popen(
        [sys.executable, "-B", "-m", "harness.remote_target", target_file],
        start_new_session=True,
        env=environment,
        stdout=subprocess.PIPE,
    ) as process:
        try:
            stdout, _ = process.communicate(timeout=REFERENCE_BUDGET)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            raise TimeoutError(
                f"Benchmark reference check exceeded its {REFERENCE_BUDGET}s budget"
            ) from None
        if process.returncode:
            raise subprocess.CalledProcessError(process.returncode, process.args)
        return json.loads(stdout)


class LaunchBudget:
    def __init__(self, deadline, estimate, candidate_estimate):
        self.deadline = deadline
        self.estimate = estimate
        self.anchor_seconds = estimate
        self.candidate_seconds = candidate_estimate

    @contextmanager
    def launch(self, *, anchor):
        started = monotonic()
        # Every launch must leave room for the final path check. Candidates also owe a control.
        required = self.estimate if anchor else self.candidate_seconds + self.anchor_seconds
        if started + required + REFERENCE_BUDGET >= self.deadline:
            phase = (
                "the anchor and final path check"
                if anchor
                else "another launch and audited checkpoint"
            )
            raise TimeoutError(f"Insufficient job time for {phase}")
        try:
            yield
        finally:
            elapsed = monotonic() - started
            if anchor:
                self.anchor_seconds = max(self.anchor_seconds, elapsed)
            else:
                self.candidate_seconds = max(self.candidate_seconds, elapsed)


def budget_launches(profile, target_profile, started):
    window_budget = profile["repeat"] * (profile["seconds"] + profile["warmup_seconds"])
    if 2 * window_budget + 120 >= target_profile.lease_seconds:
        raise ValueError("Leave at least two minutes of the target lease for setup and evidence")
    launch_budget = window_budget + 120 + CHECKPOINT_TIMEOUT
    candidate_budget = launch_budget + window_budget
    if profile["launches"] * candidate_budget + 2 * launch_budget + 300 >= COHORT_BUDGET:
        raise ValueError("Leave at least five minutes of the job budget for setup and evidence")
    return LaunchBudget(started + COHORT_BUDGET, launch_budget, candidate_budget)


def run_action(action, environment, run_cohort):
    runner = Path(environment["RUNNER_TEMP"])
    settings = connection_settings(environment, runner)
    scenario = settings["BENCHMARK_SCENARIO"]
    if scenario not in SCENARIOS:
        raise ValueError(f"Unknown benchmark scenario {scenario}")
    results = runner / "benchmark-evidence" / scenario
    if action == "audit":
        audit_evidence(results, secret_markers(settings))
        return 0
    if action != "run":
        raise ValueError("Expected run or audit")
    for name in (
        "BENCHMARK_SSH_DESTINATION",
        "BENCHMARK_ENDPOINT",
        "BENCHMARK_SSH_PRIVATE_KEY",
        "BENCHMARK_SSH_HOST_KEYS",
        "BENCHMARK_TARGET_PROFILE",
    ):
        environment.pop(name, None)
    credentials = {name: environment.pop(name, "") for name in ARTIFACT_CREDENTIALS}
    for name in credentials:
        settings.pop(name, None)
    if not credentials["ACTIONS_RUNTIME_TOKEN"] or not credentials["ACTIONS_RESULTS_URL"]:
        raise ValueError("Run the workload through the checkpointing Actions adapter")
    return run_cohort(
        settings,
        results=results,
        budget=budget_launches,
        checkpoint=partial(checkpoint_launch, credentials=credentials),
    )
