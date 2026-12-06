"""Check benchmark artifacts for private connection details before upload."""

import gzip
import os
import shutil
import tarfile
import zipfile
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


def audit_stream(stream, markers, *, depth=0):
    if depth > 12:
        raise ValueError("Too many nested compressed evidence files")
    overlap = max(map(len, markers)) - 1
    tail = stream.read(6)
    if tail.startswith((b"PK\x03\x04", b"PK\x05\x06", b"\x1f\x8b")):
        with TemporaryFile() as child:
            child.write(tail)
            while chunk := stream.read(1024 * 1024):
                child.write(chunk)
                contents = tail + chunk
                check_bytes(contents, markers)
                tail = contents[-overlap:] if overlap else b""
            child.seek(0)
            prefix = child.read(6)
            check_bytes(prefix, markers)
            child.seek(0)
            if prefix.startswith(b"PK"):
                with zipfile.ZipFile(child) as archive:
                    check_bytes(archive.comment, markers)
                    for member in archive.infolist():
                        check_bytes(
                            member.filename.encode() + member.comment + member.extra, markers
                        )
                        with archive.open(member) as data:
                            audit_member(member.filename, data, markers, depth + 1)
            else:
                with gzip.GzipFile(fileobj=child, mode="rb") as data:
                    audit_stream(data, markers, depth=depth + 1)
        return
    check_bytes(tail, markers)
    while chunk := stream.read(1024 * 1024):
        contents = tail + chunk
        check_bytes(contents, markers)
        tail = contents[-overlap:] if overlap else b""


def archive_name(name):
    return name.removesuffix(".partial").endswith((".tar", ".tar.gz", ".tgz"))


def audit_member(name, data, markers, depth):
    if archive_name(name):
        with TemporaryFile() as child:
            shutil.copyfileobj(data, child)
            child.seek(0)
            audit_archive(child, markers, depth)
    else:
        audit_stream(data, markers, depth=depth)


def audit_archive(stream, markers, depth=0):
    if depth > 12:
        raise ValueError("Too many nested compressed evidence files")
    with tarfile.open(fileobj=stream, mode="r|*") as archive:
        for member in archive:
            check_bytes(member.name.encode(), markers)
            check_bytes(member.linkname.encode(), markers)
            for value in member.pax_headers.values():
                check_bytes(value.encode(), markers)
            if not member.isfile():
                continue
            with archive.extractfile(member) as data:
                audit_member(member.name, data, markers, depth + 1)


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
