"""Check benchmark artifacts for private connection details before upload."""

import os
import shutil
import tarfile
from pathlib import Path
from tempfile import TemporaryFile
from urllib.parse import urlsplit


def secret_markers(environment):
    try:
        endpoint = urlsplit(environment["BENCHMARK_ENDPOINT"])
    except ValueError:
        raise ValueError("Invalid benchmark endpoint for the evidence audit") from None
    destination = environment["BENCHMARK_SSH_DESTINATION"].strip()
    key_lines = environment["BENCHMARK_SSH_PRIVATE_KEY"].splitlines()
    values = {endpoint.hostname, destination, destination.rsplit("@", 1)[-1]}
    values.update(line.strip() for line in key_lines if len(line.strip()) >= 16)
    if not endpoint.hostname or not destination or not key_lines:
        raise ValueError("Configure all benchmark connection secrets before auditing evidence")
    return tuple(value.lower().encode() for value in values)


def check_bytes(contents, markers):
    if any(marker in contents.lower() for marker in markers):
        raise ValueError("Benchmark evidence contains private connection information")


def audit_stream(stream, markers):
    overlap = max(map(len, markers)) - 1
    tail = b""
    while chunk := stream.read(1024 * 1024):
        contents = tail + chunk
        check_bytes(contents, markers)
        tail = contents[-overlap:] if overlap else b""


def archive_name(name):
    return name.removesuffix(".partial").endswith((".tar", ".tar.gz", ".tgz"))


def audit_archive(stream, markers):
    with tarfile.open(fileobj=stream, mode="r|*") as archive:
        for member in archive:
            check_bytes(member.name.encode(), markers)
            check_bytes(member.linkname.encode(), markers)
            for value in member.pax_headers.values():
                check_bytes(value.encode(), markers)
            if not member.isfile():
                continue
            with archive.extractfile(member) as data:
                if archive_name(member.name):
                    with TemporaryFile() as child:
                        shutil.copyfileobj(data, child)
                        child.seek(0)
                        audit_archive(child, markers)
                else:
                    audit_stream(data, markers)


def audit_evidence(root, markers):
    paths = (root,) if root.is_file() else root.rglob("*")
    for path in paths:
        check_bytes(path.relative_to(root.parent).as_posix().encode(), markers)
        if path.is_symlink():
            raise ValueError("Benchmark artifacts must not contain filesystem symlinks")
        if path.is_file():
            with path.open("rb") as stream:
                if archive_name(path.name):
                    audit_archive(stream, markers)
                else:
                    audit_stream(stream, markers)


if __name__ == "__main__":
    audit_evidence(
        Path(os.environ["RUNNER_TEMP"]) / "benchmark-evidence", secret_markers(os.environ)
    )
