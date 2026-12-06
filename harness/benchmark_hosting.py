"""External target configuration, Actions job budgets and evidence checkpoints."""

import json
import os
import shutil
import signal
import subprocess
import sys
from contextlib import contextmanager, suppress
from functools import partial
from pathlib import Path
from time import monotonic

from harness.evidence_audit import audit_evidence, secret_markers
from harness.remote_target import TargetProfile
from harness.resource_timeline import clock_anchor
from harness.runtime import ROOT, read_json, write_json

REFERENCE_BUDGET = 120
CHECKPOINT_TIMEOUT = 240
COHORT_BUDGET = 40 * 60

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
    if output is not None:
        audit_evidence(output, markers)
        files.extend(output / name for name in ("evidence.tar.gz", "evidence.tar.gz.sha256"))
    for path in files[:2]:
        audit_evidence(path, markers)
    part = output.name if output is not None else "manifest"
    artifact = f"benchmark-cycle-{cohort['github_run_attempt']}-{part}"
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
    if output is not None:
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
        except BaseException:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            raise
        if process.returncode:
            raise subprocess.CalledProcessError(process.returncode, process.args)
        return json.loads(stdout)


@contextmanager
def phase(phases, name):
    record = {"start": clock_anchor()}
    phases[name] = record
    try:
        yield
    finally:
        record["end"] = clock_anchor()


class CycleDeadline(BaseException):
    """Stop the complete dispatch even during a blocking build or measurement."""


class LaunchBudget:
    def __init__(self, durations, started):
        self.durations = durations
        self.deadline = started + COHORT_BUDGET

    @contextmanager
    def enforce_deadline(self):
        def expired(signum, frame):
            # Propagate through window code which converts ordinary execution failures to evidence.
            raise CycleDeadline("Benchmark controller exceeded the 40-minute budget")

        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("Benchmark controller budget exhausted")
        previous = signal.signal(signal.SIGALRM, expired)
        signal.setitimer(signal.ITIMER_REAL, remaining)
        try:
            yield
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)

    def check(self, launch):
        remaining = self.durations[launch:]
        # Startup, conformance and checkpoints share the balance of the job budget.
        if monotonic() + sum(remaining) + REFERENCE_BUDGET >= self.deadline:
            raise TimeoutError(
                "Insufficient time for the remaining launches and final reference check"
            )


def budget_launches(durations, profile, started):
    if max(durations) + 120 >= profile.lease_seconds:
        raise ValueError("Leave at least two minutes of the target lease for setup and evidence")
    job = LaunchBudget(durations, started)
    job.check(0)
    return job


def run_action(action, environment, controller):
    runner = Path(environment["RUNNER_TEMP"])
    results = runner / "benchmark-evidence/cycle"
    if action == "audit" and (
        (runner / "benchmark-manifest-uploaded").exists()
        or not all((results / name).is_file() for name in (COHORT_FILE, GENERATOR_INVENTORY))
    ):
        return 0
    settings = connection_settings(environment, runner)
    if action == "audit":
        for name in (COHORT_FILE, GENERATOR_INVENTORY):
            audit_evidence(results / name, secret_markers(settings))
        with open(environment["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            output.write("ready=true\n")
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
    return controller(
        settings,
        results=results,
        budget=budget_launches,
        checkpoint=partial(checkpoint_launch, credentials=credentials),
    )
