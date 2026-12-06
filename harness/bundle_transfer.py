"""Bind the target transfer to the artifacts produced by the build job."""

import hashlib
import json
import os
import re
import sys
from pathlib import Path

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


if __name__ == "__main__":
    directory = Path(os.environ["RUNNER_TEMP"]) / "benchmark-input-bundles"
    if sys.argv[1:] == ["describe"]:
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            print(
                "bundles=" + json.dumps(bundle_metadata(directory), separators=(",", ":")),
                file=output,
            )
    elif sys.argv[1:] == ["verify"]:
        verify_bundles(directory, json.loads(os.environ["BENCHMARK_BUNDLE_METADATA"]))
    else:
        sys.exit("Expected describe or verify")
