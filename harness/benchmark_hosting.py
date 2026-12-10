"""External target configuration, Actions job budgets and evidence checkpoints."""

import ctypes
import json
import os
import shutil
import signal
import subprocess
import sys
from contextlib import contextmanager, suppress
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from harness.bundle_transfer import archive_path, check_metadata
from harness.evidence_audit import PrivateConnectionInformation, audit_evidence, secret_markers
from harness.remote_target import TargetProfile
from harness.runtime import ROOT, read_json, sha256_file, write_json

REFERENCE_BUDGET = 120
CHECKPOINT_TIMEOUT = 60
# Admission reserves include setup, warm-up transitions, postflight and packing.
LAUNCH_OVERHEAD = 45
CONFORMANCE_RESERVE = 90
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


def stage_public_bundles(runner, expected, markers):
    check_metadata(expected)
    # Only the audited copy receives the artifact name consumed by the publisher.
    with TemporaryDirectory(dir=runner) as temp:
        staging = Path(temp) / "audited"
        staging.mkdir()
        for role in ("control", "candidate"):
            source = archive_path(runner / "benchmark-input-bundles", role)
            path = staging / source.name
            shutil.copyfile(source, path)
            if (path.stat().st_size, sha256_file(path)) != (
                expected[role]["bytes"],
                expected[role]["sha256"],
            ):
                raise ValueError(f"{role} bundle differs from the build job output")
            audit_evidence(path, markers)
        return staging.rename(runner / "benchmark-audited-bundles")


def upload_artifact(name, root, files, credentials, timeout):
    subprocess.run(
        ["node", ROOT / ".github/benchmark-artifacts/upload.mjs", name, root, *files],
        check=True,
        timeout=timeout,
        env={**os.environ, **credentials},
    )


@contextmanager
def execution_deadline(seconds, message):
    def expired(*_):
        raise TimeoutError(message)

    previous = signal.signal(signal.SIGALRM, expired)
    try:
        signal.setitimer(signal.ITIMER_REAL, seconds)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


class UnsafeCheckpoint(ValueError):
    """A launch archive cannot be retained in the artifact service."""


def checkpoint_launch(results, output, cohort, markers, credentials):
    with execution_deadline(
        CHECKPOINT_TIMEOUT, "Evidence checkpoint exceeded its audit and upload budget"
    ):
        files = [results / COHORT_FILE, results / GENERATOR_INVENTORY]
        if output is not None:
            try:
                audit_evidence(output, markers)
            except PrivateConnectionInformation as error:
                raise UnsafeCheckpoint(str(error)) from None
            files.extend(output / name for name in ("evidence.tar.gz", "evidence.tar.gz.sha256"))
        for path in files[:2]:
            audit_evidence(path, markers)
        part = output.name if output is not None else "manifest"
        name = f"benchmark-cycle-{cohort['github_run_attempt']}-{part}"
        upload_artifact(name, results, files, credentials, CHECKPOINT_TIMEOUT)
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


class LaunchBudget:
    def __init__(self, durations, profile, started):
        self.launches = [
            seconds + LAUNCH_OVERHEAD + (CONFORMANCE_RESERVE if number in (0, 1) else 0)
            for number, seconds in enumerate(durations)
        ]
        self.lease = profile.lease_seconds
        self.deadline = started + COHORT_BUDGET

    def reserve(self, launch):
        remaining = self.launches[launch:]
        checkpoints = len(remaining) + 1  # Includes the final manifest.
        return sum(remaining) + CHECKPOINT_TIMEOUT * checkpoints + REFERENCE_BUDGET

    def check(self, launch):
        if monotonic() + self.reserve(launch) >= self.deadline:
            raise TimeoutError(
                "Insufficient time for the remaining launches, uploads and reference"
            )

    def measure(self, launch):
        # A slow launch can use spare time up to its lease or the deadline needed
        # to retain this checkpoint and finish the remaining planned work.
        available = self.deadline - monotonic() - self.reserve(launch + 1) - CHECKPOINT_TIMEOUT
        timeout = min(self.lease, available)
        if timeout <= 0:
            raise TimeoutError("Launch would consume its evidence checkpoint reserve")

        return execution_deadline(timeout, "Launch exceeded its reserved execution time")


def budget_launches(durations, profile, started):
    job = LaunchBudget(durations, profile, started)
    if max(job.launches) + CHECKPOINT_TIMEOUT >= profile.lease_seconds:
        raise ValueError("Insufficient target lease for launch setup, conformance and evidence")
    job.check(0)
    return job


def run_action(action, environment, controller):
    runner = Path(environment["RUNNER_TEMP"])
    results = runner / "benchmark-evidence/cycle"
    if action == "audit" and not all(
        (results / name).is_file() for name in (COHORT_FILE, GENERATOR_INVENTORY)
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
    # This operation requires the live target's redaction markers. Keep audit and
    # transfer inside the same 40-minute supervisor as the measurement controller.
    audited = stage_public_bundles(
        runner, json.loads(environment["BENCHMARK_BUNDLE_METADATA"]), secret_markers(settings)
    )
    remaining = float(environment["BENCHMARK_STARTED"]) + COHORT_BUDGET - monotonic()
    if remaining <= 0:
        raise TimeoutError("Benchmark deadline expired during the public bundle audit")
    upload_artifact(
        f"benchmark-bundles-{environment['GITHUB_RUN_ATTEMPT']}",
        audited,
        [audited / "candidate.tar.gz", audited / "control.tar.gz"],
        credentials,
        remaining,
    )
    return controller(
        settings,
        results=results,
        budget=budget_launches,
        checkpoint=partial(checkpoint_launch, credentials=credentials),
    )


def stop_descendants():
    # The Linux subreaper adopts even workers that created their own session.
    # Killing and reaping each generation exposes its surviving children here.
    children = Path("/proc/thread-self/children")
    while pids := children.read_text().split():
        for pid_text in pids:
            pid = int(pid_text)
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)


def supervise(command, started):
    remaining = started + COHORT_BUDGET - monotonic()
    if remaining <= 0:
        print("Benchmark exceeded its 40-minute budget", file=sys.stderr)
        return 124
    libc = ctypes.CDLL(None, use_errno=True)
    pr_set_child_subreaper = 36
    if libc.prctl(pr_set_child_subreaper, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "Cannot supervise benchmark descendants")

    def cancelled(signum, _frame):
        raise SystemExit(128 + signum)

    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, cancelled)
    try:
        return subprocess.run(command, timeout=remaining).returncode
    except subprocess.TimeoutExpired:
        print("Benchmark exceeded its 40-minute budget", file=sys.stderr)
        return 124
    finally:
        for signum in (signal.SIGINT, signal.SIGTERM):
            signal.signal(signum, signal.SIG_IGN)
        stop_descendants()


if __name__ == "__main__":
    if sys.argv[1:] == ["prepare"]:
        command = ["/bin/bash", ROOT / ".github/scripts/prepare-benchmark-cycle.sh"]
    elif sys.argv[1:] == ["measure"]:
        command = [sys.executable, "-B", "-m", "harness.benchmark_actions", "run"]
    else:
        sys.exit("Expected prepare or measure")
    sys.exit(supervise(command, float(os.environ["BENCHMARK_STARTED"])))
