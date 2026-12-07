"""Control a dedicated benchmark target over SSH, separate from workload traffic."""

import json
import os
import shutil
import subprocess
import sys
from contextlib import contextmanager, suppress
from pathlib import Path
from time import monotonic, monotonic_ns
from urllib.parse import urlsplit
from uuid import uuid4

from harness.bundle_transfer import (
    PUBLIC_BUILD_FIELDS,
    ROLES,
    archive_path,
    bundle_metadata,
    check_metadata,
)
from harness.host_inventory import check_cpu_cores, external_deployment
from harness.reference_path import sample_reference, target_cpu_reference
from harness.runtime import CONTROL_ID, write_json
from harness.ssh_transport import ControlChannel, TargetProfile, worker_channel
from harness.target_contract import (
    CLEANUP_SECONDS,
    CONTROL_SECONDS,
    TARGET_CONTRACT_VERSION,
    RemoteOperations,
    check_contract,
    check_cycle,
    check_prepared_build,
    check_target_ready,
)
from harness.window_quality import TRANSFER_SECONDS


def check_reference_path(profile, *, environment):
    with subprocess.Popen(
        profile.command(environment.get("BENCHMARK_SSH_CONFIG")),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as process:
        channel = ControlChannel(process)
        try:
            begin = monotonic_ns()
            channel.send(
                "reference",
                contract_version=TARGET_CONTRACT_VERSION,
                backend_port=profile.backend_port,
                revision=profile.revision,
            )
            reply = channel.reply()
            received = monotonic_ns()
            if reply.get("ready") is not True:
                raise ValueError("External benchmark reference endpoint did not become ready")
            check_contract(reply)
            affinity = os.sched_getaffinity(0)
            selected = (
                set(json.loads(environment["BENCHMARK_REFERENCE_CPUS"]))
                if "BENCHMARK_REFERENCE_CPUS" in environment
                else affinity
            )
            if not selected or not selected <= affinity:
                raise ValueError("Reference CPUs are outside the generator affinity")
            try:
                os.sched_setaffinity(0, selected)
                samples = sample_reference(
                    profile.benchmark_endpoint, transfer_seconds=TRANSFER_SECONDS
                )
                cpu, stages = target_cpu_reference()
                samples.update(
                    target_cpu=reply["target_cpu"],
                    target_cpu_stages=reply["target_cpu_stages"],
                    target_request={"start_ns": begin, "end_ns": received},
                    target_boot_sha256=reply["target_boot_sha256"],
                    generator_cpu=cpu,
                    generator_cpu_stages=stages,
                    target_environment=reply["target_environment"],
                )
            finally:
                os.sched_setaffinity(0, affinity)
            channel.send("stop")
            if process.wait(timeout=15):
                raise ValueError("External benchmark reference endpoint failed to stop")
            return samples
        finally:
            if process.poll() is None:
                process.kill()


@contextmanager
def prepared_target_builds(profile, candidate, directory, metadata, *, ssh_config=None):
    if not isinstance(profile, TargetProfile):
        profile = TargetProfile.read(profile)
    server = f"{candidate.language}/{candidate.name}"
    check_metadata(metadata)
    with worker_channel(profile.command(ssh_config)) as channel:
        channel.send(
            "prepare",
            contract_version=TARGET_CONTRACT_VERSION,
            revision=profile.revision,
            workspace_dir=profile.workspace_dir,
            server=server,
            bundles=metadata,
            preflight=True,
        )
        preflight = channel.reply()
        if preflight.get("ready") is not True:
            raise ValueError(
                f"External target preflight failed: {preflight.get('error', 'not ready')}"
            )
        check_contract(preflight)
        try:
            for role in ROLES:
                with archive_path(directory, role).open("rb") as file:
                    shutil.copyfileobj(file, channel.process.stdin, 1024 * 1024)
            channel.process.stdin.flush()
        except BrokenPipeError:
            # The worker may reject the header or first archive and return its error early.
            pass
        reply = channel.reply(profile.lease_seconds + CONTROL_SECONDS)
        if "error" in reply:
            raise ValueError(f"External bundle installation failed: {reply['error']}")
        check_contract(reply)
        builds = reply.get("builds")
        if not isinstance(builds, dict) or set(builds) != {server, CONTROL_ID}:
            raise ValueError("External target did not install every requested adapter")
        for role, key in (("candidate", server), ("control", CONTROL_ID)):
            build = builds[key]
            check_prepared_build(build)
            if (build["bundle_sha256"], build["bundle_bytes"]) != (
                metadata[role]["sha256"],
                metadata[role]["bytes"],
            ):
                raise ValueError(f"External target installed a different {role} bundle")
        yield builds
        channel.send("stop")
        if channel.process.wait(timeout=15):
            raise ValueError("External target failed to release prepared builds")


class RemoteTargetSession(RemoteOperations):
    """Use the same target operations on an external machine with a configured endpoint."""

    def __init__(self, adapter, workspace, profile, *, load_cpus, ssh_config=None, bundle_dir=None):
        self.bundle_dir = bundle_dir
        self.adapter = adapter
        self.ssh_config = ssh_config
        self.evidence = workspace / "evidence"
        self.profile = (
            profile if isinstance(profile, TargetProfile) else TargetProfile.read(profile)
        )
        self.generator_cores = check_cpu_cores(load_cpus)
        self.channel = None
        self.control_finished = False

    @contextmanager
    def running(self, scenario, *, seed):
        if self.bundle_dir is None:
            raise ValueError(
                "Provide --target-bundles from harness.run_bundle for an external target"
            )
        with prepared_target_builds(
            self.profile,
            self.adapter,
            self.bundle_dir,
            bundle_metadata(self.bundle_dir),
            ssh_config=self.ssh_config,
        ) as builds:
            build = builds[f"{self.adapter.language}/{self.adapter.name}"]
            with self._running(
                {"scenario": scenario, "seed": seed, "prepared_build": build}
            ) as endpoint:
                yield endpoint

    def running_cycle(self, order, seeds, prepared_build, launch_number):
        request = {
            "scenario": "cycle",
            "order": list(order),
            "seeds": seeds,
            "launch": launch_number,
            "prepared_build": prepared_build,
        }
        check_cycle(request)
        return self._running(request)

    @contextmanager
    def _running(self, workload):
        profile = self.profile
        run_id = uuid4().hex
        scenario = workload["scenario"]
        cycle = {}
        if scenario == "cycle":
            cycle = {
                "contract_version": TARGET_CONTRACT_VERSION,
                **{key: workload[key] for key in ("launch", "order", "seeds")},
                **{key: workload["prepared_build"][key] for key in PUBLIC_BUILD_FIELDS},
            }
        write_json(
            self.evidence / "remote-target.json",
            {
                **cycle,
                "run_id": run_id,
                "revision": profile.revision,
                "benchmark_port": urlsplit(profile.benchmark_endpoint).port or 80,
                "backend_port": profile.backend_port,
                "lease_seconds": profile.lease_seconds,
                **external_deployment(scenario, profile.machine, profile.traffic_path),
                "generator_cpu_topology": self.generator_cores,
                "generator_runner": os.environ.get("RUNNER_NAME"),
                "generator_image": os.environ.get("ImageVersion"),
                "github_run_id": os.environ.get("GITHUB_RUN_ID"),
            },
        )
        command = profile.command(self.ssh_config) if self.ssh_config else profile.command()
        with worker_channel(command) as channel:
            self.channel = channel
            self.control_finished = False
            try:
                identity = {
                    "language": self.adapter.language,
                    "adapter": self.adapter.name,
                    **workload,
                    "revision": profile.revision,
                    "run_id": run_id,
                }
                ready = self.request(
                    "start",
                    contract_version=TARGET_CONTRACT_VERSION,
                    **identity,
                    backend_port=profile.backend_port,
                    workspace_dir=profile.workspace_dir,
                    lease_seconds=profile.lease_seconds,
                    machine=profile.machine,
                    traffic_path=profile.traffic_path,
                )
                if not ready.get("ready"):
                    self.collect(ready)
                    raise ValueError("Target did not report readiness")
                check_target_ready(ready, identity)
                try:
                    yield profile.benchmark_endpoint
                except BaseException:
                    channel.cleanup_deadline = monotonic() + CLEANUP_SECONDS
                    with suppress(OSError, ValueError):
                        self.stop()
                    raise
                else:
                    self.stop()
                if channel.process.wait(timeout=15):
                    raise ValueError("Target control process failed after returning evidence")
            finally:
                self.channel = None

    def stop(self):
        if self.control_finished:
            return
        if self.channel.awaiting_reply:
            self.channel.reply()
        if self.channel.archive_reply is not None:
            self.control_finished = True
            self.collect(self.channel.archive_reply)
        else:
            reply = self.request("stop")
            if not self.control_finished:
                self.collect(reply)

    def request(self, operation, **arguments):
        try:
            self.channel.send(operation, **arguments)
        except BrokenPipeError as error:
            # Close the failed buffer here so Popen cannot flush it again on exit.
            with suppress(BrokenPipeError):
                self.channel.process.stdin.close()
            self.control_finished = True
            try:
                reply = self.channel.reply()
            except OSError, ValueError:
                raise error from None
            if "archive" not in reply and "error" not in reply:
                raise error from None
        else:
            # A startup lease expiry still produces an archive after target cleanup.
            timeout = CONTROL_SECONDS + (self.profile.lease_seconds if operation == "start" else 0)
            reply = self.channel.reply(timeout)
        if "archive" in reply:
            self.control_finished = True
            self.collect(reply)
        return reply

    def collect(self, reply):
        if "archive" in reply:
            self.channel.fetch(reply["archive"], self.evidence / "remote-target.tar.gz")
        if "error" in reply:
            raise ValueError(f"External target failed: {reply['error']}")
        if "archive" not in reply:
            raise ValueError("External target did not send its evidence archive")

    def call(self, operation, **arguments):
        reply = self.request(operation, **arguments)
        if "error" in reply:
            raise ValueError(f"External target {operation} failed: {reply['error']}")
        if "result" not in reply:
            raise ValueError(f"External target {operation} did not return a result")
        return reply["result"]


if __name__ == "__main__":
    print(
        json.dumps(
            check_reference_path(TargetProfile.read(Path(sys.argv[1])), environment=os.environ)
        )
    )
