"""Serve the benchmark target session on the dedicated Linux machine."""

import fcntl
import json
import os
import platform
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

from harness.bundle_transfer import archive_path, receive_bundles
from harness.host_inventory import boot_digest, external_deployment, target_environment
from harness.measure import bundle
from harness.reference_path import reference_server, target_cpu_reference
from harness.runtime import (
    CONTROL_ADAPTER,
    ROOT,
    Adapter,
    read_json,
    require_python,
    seal_prepared_build,
    sha256_file,
    write_json,
)
from harness.target_contract import (
    TARGET_CONTRACT_VERSION,
    check_contract,
    check_cycle,
    check_prepared_build,
    execute_target_operation,
    target_ready,
)
from harness.target_isolation import isolated_workspace
from harness.target_session import external_session
from harness.target_updates import check_updates
from harness.verify import SCENARIOS

FAILURES = (AssertionError, OSError, RuntimeError, ValueError, subprocess.SubprocessError)
# A shared path keeps different checkout and workspace configurations mutually exclusive.
# The opened inode is validated before use and is never read, written, or removed.
TARGET_LOCK = Path("/tmp/fair-benchmarks-target.lock")  # NOSONAR(S5443)


class TargetInterrupted(Exception):
    pass


def send(output, response):
    output.write((json.dumps(response) + "\n").encode())
    output.flush()


def serve_target(session, reader, output, identity=None, *, execute=execute_target_operation):
    send(output, target_ready(identity))
    for line in reader:
        request = json.loads(line)
        command = request["command"]
        if command == "stop":
            return
        try:
            result = execute(session, command, request)
        except FAILURES as error:
            send(output, {"error": str(error) or type(error).__name__})
        else:
            send(output, {"result": result})
    raise ValueError("Target control connection disconnected before shutdown")


@contextmanager
def target_lock():
    workspace = isolated_workspace()
    path = workspace / ".worker.lock" if workspace else TARGET_LOCK
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags, 0o600), "a") as lock:
        info = os.fstat(lock.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_nlink != 1
            or info.st_mode & 0o077
        ):
            raise ValueError(
                "The benchmark target lock must be a private regular file owned by the target account"
            )
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError("Another run is using the target machine") from error
        yield


def check_revision(request):
    if isolated_workspace():
        if Path("/etc/fair-benchmarks/ready").read_text().strip() != request["revision"]:
            raise ValueError("Isolated checkout has another revision")
        return
    if os.environ.get("BENCHMARK_VERIFIED_REVISION") != request["revision"]:
        raise ValueError("Start the external worker through the checkout-verifying SSH launcher")


def check_port(request):
    port = request["backend_port"]
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Invalid backend loopback port")
    return port


def workspace_base(request):
    base = Path(request["workspace_dir"])
    trusted = isolated_workspace()
    if trusted and base != trusted:
        raise ValueError("Unexpected isolated target workspace")
    if not base.is_absolute():
        raise ValueError("The target workspace must be an absolute path")
    base.mkdir(parents=True, exist_ok=True)
    return base


def managed_ubuntu():
    return os.environ.get("BENCHMARK_TARGET_OS_PROFILE") == "managed-ubuntu"


def install_received_bundles(directory, metadata, server):
    from harness.jdk import install_archive
    from harness.run_bundle import install_bundle, install_conformance

    candidate = Adapter(*server.split("/", 1))
    control = Adapter("python", CONTROL_ADAPTER)
    if candidate == control:
        raise ValueError("Select a submitted server for the candidate bundle")
    release_path = archive_path(directory, "release")
    release = read_json(release_path)
    home = install_archive(archive_path(directory, "jdk"), directory / "jdk", release)
    os.environ.update(
        JAVA_HOME=str(home), PILOT_JAVA_HOME=str(home), BENCHMARK_JDK_RELEASE_FILE=str(release_path)
    )
    installed_jdk = {
        "build": release["build"],
        "architecture": platform.machine(),
        "archive_sha256": metadata["jdk"]["sha256"],
        "release_sha256": metadata["release"]["sha256"],
    }
    install_conformance(archive_path(directory, "conformance"), directory / "conformance")
    builds = {}
    for role, adapter in (("candidate", candidate), ("control", control)):
        key = f"{adapter.language}/{adapter.name}"
        workspace = directory / key
        prepared = install_bundle(archive_path(directory, role), adapter, workspace)
        write_json(workspace / "evidence/runtime-jdk.json", installed_jdk)
        write_json(workspace / "bundle-transfer.json", metadata[role])
        builds[key] = {
            **seal_prepared_build(prepared, workspace),
            "build_id": directory.name,
            "bundle_sha256": metadata[role]["sha256"],
            "bundle_bytes": metadata[role]["bytes"],
        }
    return builds


def serve_prepared_builds(request, reader, output):
    check_revision(request)
    base = workspace_base(request)
    signal.alarm(40 * 60)
    try:
        with tempfile.TemporaryDirectory(dir=base, prefix="prepared-") as temporary:
            directory = Path(temporary)
            if isolated_workspace():
                directory.chmod(0o711)
            with target_lock():
                metadata = request.get("bundles")
                if managed_ubuntu() and not isolated_workspace():
                    check_updates()
                if request.get("preflight"):
                    if not shutil.which("openssl"):
                        raise ValueError("Install OpenSSL on the external target")
                    if managed_ubuntu():
                        target_environment()
                    send(output, {"contract_version": TARGET_CONTRACT_VERSION, "ready": True})
                receive_bundles(reader, directory, metadata)
                builds = install_received_bundles(directory, metadata, request["server"])
            send(output, {"contract_version": TARGET_CONTRACT_VERSION, "builds": builds})
            # EOF also releases the private build workspaces on controller cancellation.
            line = reader.readline()
            if line and json.loads(line) != {"command": "stop"}:
                raise ValueError("Expected the prepared build session to stop")
    finally:
        signal.alarm(0)


def target_archive(request, reader, output):
    check_revision(request)
    scenario = request["scenario"]
    if scenario == "cycle":
        check_cycle(request)
    elif scenario not in SCENARIOS:
        raise ValueError(f"Unknown benchmark scenario {scenario}")
    check_prepared_build(request.get("prepared_build"))
    check_port(request)
    lease = request["lease_seconds"]
    if type(lease) is not int or not 1 <= lease <= 86400:
        raise ValueError("Invalid target session lifetime")
    run_id = request["run_id"]
    if not isinstance(run_id, str) or not re.fullmatch(r"[0-9a-f]{32}", run_id):
        raise ValueError("Invalid target run ID")
    base = workspace_base(request)
    record = base / run_id
    error_message = None
    with target_lock():
        record.mkdir()
        with tempfile.TemporaryDirectory(dir=base, prefix="benchmark-target.") as temporary:
            workspace = Path(temporary)
            if isolated_workspace():
                workspace.chmod(0o711)
            evidence = workspace / "evidence"
            evidence.mkdir()
            signal.alarm(lease)
            try:
                write_json(
                    evidence / "target-deployment.json",
                    external_deployment(
                        scenario, request.get("machine"), request.get("traffic_path")
                    ),
                )
                with external_session(request, workspace) as session:
                    try:
                        serve_target(session, reader, output, request)
                    finally:
                        protect_cleanup()
            except (*FAILURES, KeyboardInterrupt, TargetInterrupted) as error:
                error_message = str(error) or type(error).__name__
                failure_path = evidence / "target-failure.txt"
                failure_path.write_text(error_message + "\n")
            finally:
                protect_cleanup()
            archive = bundle(workspace, evidence, compresslevel=1)
            archive.rename(record / archive.name)
            archive.with_suffix(".gz.sha256").rename(
                record / archive.with_suffix(".gz.sha256").name
            )
    return record / "evidence.tar.gz", error_message


def protect_cleanup():
    signal.alarm(0)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)


def stop_worker(signum, _frame):
    protect_cleanup()
    raise TargetInterrupted(f"Target control worker interrupted by {signal.Signals(signum).name}")


def main(reader, output):
    try:
        require_python()
        if Path.cwd().resolve() != ROOT:
            raise ValueError("Start the target worker from the configured checkout")
        request = json.loads(reader.readline())
        check_contract(request)
        if request["command"] == "reference":
            signal.alarm(120)
            check_revision(request)
            if managed_ubuntu() and not isolated_workspace():
                check_updates()
            with target_lock(), reference_server(check_port(request)):
                cpu, stages = target_cpu_reference()
                send(
                    output,
                    {
                        "ready": True,
                        "contract_version": TARGET_CONTRACT_VERSION,
                        "target_cpu": cpu,
                        "target_cpu_stages": stages,
                        "target_boot_sha256": boot_digest(),
                        "target_environment": target_environment()
                        if managed_ubuntu()
                        else {"profile": "generic-linux"},
                    },
                )
                if json.loads(reader.readline()) != {"command": "stop"}:
                    raise ValueError("Expected the reference session to stop")
            signal.alarm(0)
            return
        if request["command"] == "prepare":
            serve_prepared_builds(request, reader, output)
            return
        if request["command"] != "start":
            raise ValueError("The target worker requires a start request")
        archive, error = target_archive(request, reader, output)
        reply = {"archive": {"bytes": archive.stat().st_size, "sha256": sha256_file(archive)}}
        if error is not None:
            reply["error"] = error
        send(output, reply)
        with archive.open("rb") as file:
            shutil.copyfileobj(file, output)
        output.flush()
    except (*FAILURES, TargetInterrupted) as error:
        send(output, {"error": str(error) or type(error).__name__})


if __name__ == "__main__":
    signal.signal(signal.SIGHUP, stop_worker)
    signal.signal(signal.SIGTERM, stop_worker)
    signal.signal(signal.SIGALRM, stop_worker)
    with os.fdopen(os.dup(sys.stdout.fileno()), "wb") as protocol:
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
        main(sys.stdin.buffer, protocol)
