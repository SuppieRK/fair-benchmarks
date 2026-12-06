"""Bind the target transfer to the artifacts produced by the build job."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from harness.runtime import sha256_file

INPUT_FILES = {
    "candidate": "candidate.tar.gz",
    "control": "control.tar.gz",
    "conformance": "conformance.tar.gz",
    "jdk": "target-temurin.tar.gz",
    "release": "temurin-release.json",
}
ROLES = tuple(INPUT_FILES)
PUBLIC_BUILD_FIELDS = ("build_sha256", "dependencies_sha256", "bundle_sha256", "bundle_bytes")


def archive_path(directory, role):
    return directory / INPUT_FILES[role]


def bundle_metadata(directory):
    result = {}
    for role in ROLES:
        path = archive_path(directory, role)
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Missing regular {role} bundle")
        result[role] = {"sha256": sha256_file(path), "bytes": path.stat().st_size}
    check_metadata(result)
    return result


def check_metadata(metadata):
    if not isinstance(metadata, dict) or set(metadata) != set(ROLES):
        raise ValueError("Expected candidate, control, conformance and JDK inputs")
    for role, record in metadata.items():
        if (
            not isinstance(record, dict)
            or set(record) != {"bytes", "sha256"}
            or type(record["bytes"]) is not int
            or record["bytes"] < 1
            or not isinstance(record["sha256"], str)
            or not re.fullmatch(r"[a-f0-9]{64}", record["sha256"])
        ):
            raise ValueError(f"Invalid {role} bundle identity")


def receive_bundles(reader, directory, metadata):
    check_metadata(metadata)
    for role in ROLES:
        remaining = metadata[role]["bytes"]
        digest = hashlib.sha256()
        with archive_path(directory, role).open("xb") as file:
            while remaining:
                chunk = reader.read(min(remaining, 1024 * 1024))
                if not chunk:
                    raise ValueError(f"Truncated {role} bundle")
                file.write(chunk)
                digest.update(chunk)
                remaining -= len(chunk)
        if digest.hexdigest() != metadata[role]["sha256"]:
            raise ValueError(f"Incorrect {role} bundle checksum")


def verify_bundles(directory, expected):
    check_metadata(expected)
    if bundle_metadata(directory) != expected:
        raise ValueError("Downloaded bundles differ from the build job outputs")


def build_inputs(server, directory):
    """Assemble a complete offline transfer on a machine matching the target architecture."""
    from harness.automation import select_server
    from harness.jdk import current_release, fetch_archive, install_archive

    adapter = select_server(server)
    selected = f"{adapter['language']}/{adapter['adapter']}"
    directory = directory.absolute()
    directory.parent.mkdir(parents=True, exist_ok=True)
    if directory.exists() and (not directory.is_dir() or any(directory.iterdir())):
        raise ValueError("Choose a fresh output directory for the target bundles")
    release = current_release()
    with TemporaryDirectory(dir=directory.parent) as temp:
        scratch = Path(temp)
        inputs = scratch / "inputs"
        inputs.mkdir()
        record = archive_path(inputs, "release")
        record.write_text(json.dumps(release, sort_keys=True) + "\n")
        archive = archive_path(inputs, "jdk")
        fetch_archive(release, archive)
        environment = {**os.environ, "BENCHMARK_JDK_RELEASE_FILE": str(record)}
        if adapter["language"] == "java":
            home = install_archive(archive, scratch / "jdk", release)
            environment.update(JAVA_HOME=str(home), PILOT_JAVA_HOME=str(home))
        subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "harness.run_bundle",
                "--server",
                selected,
                "--out",
                inputs,
            ],
            check=True,
            env=environment,
        )
        bundle_metadata(inputs)
        inputs.rename(directory)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("build")
    build.add_argument("--server", required=True)
    build.add_argument("--out", type=Path, required=True)
    commands.add_parser("describe")
    commands.add_parser("verify")
    args = parser.parse_args()
    if args.command == "build":
        build_inputs(args.server, args.out)
        return
    directory = Path(os.environ["RUNNER_TEMP"]) / "benchmark-input-bundles"
    if args.command == "describe":
        records = bundle_metadata(directory)
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            print("bundles=" + json.dumps(records, separators=(",", ":")), file=output)
            print("jdk_release_sha=" + records["release"]["sha256"], file=output)
    else:
        verify_bundles(directory, json.loads(os.environ["BENCHMARK_BUNDLE_METADATA"]))


if __name__ == "__main__":
    main()
