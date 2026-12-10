"""Check benchmark artifacts for private connection details before upload."""

import gzip
import os
import re
import shutil
import tarfile
import zipfile
from pathlib import Path
from tempfile import TemporaryFile
from urllib.parse import urlsplit

DIAGNOSTIC_FILES = {"generator.log", "zrk.log", "simulation.log", "receipt-failures.json"}
WHITESPACE = b" \t\r\n"


class PrivateConnectionInformation(ValueError):
    pass


def secret_markers(environment):
    try:
        endpoint = urlsplit(environment["BENCHMARK_ENDPOINT"])
    except ValueError:
        raise ValueError("Invalid benchmark endpoint for the evidence audit") from None
    destination = environment["BENCHMARK_SSH_DESTINATION"].strip()
    key_lines = environment["BENCHMARK_SSH_PRIVATE_KEY"].splitlines()
    ssh_host = destination.rsplit("@", 1)[-1]
    host = endpoint.hostname
    if not host:
        raise ValueError("Invalid benchmark endpoint for the evidence audit")
    values = {host}
    if "." not in host and ":" not in host:
        values = {f"://{host}", f"@{host}", f"hostname {host}"}
        for field in ("host", "hostname", "endpoint", "benchmark_endpoint"):
            values.update((f"{field}:{host}", f'"{field}":"{host}"', f"{field}={host}"))
    # A single-label SSH alias can also be an ordinary word in public libraries.
    # The full SSH destination and the actual benchmark endpoint remain private.
    if "@" in destination:
        values.add(destination)
    if "." not in ssh_host and ":" not in ssh_host:
        values.update((f"@{ssh_host}", f"ssh {ssh_host}", f"hostname {ssh_host}", f"://{ssh_host}"))
    else:
        values.add(ssh_host)
    material = [
        line.strip()
        for line in key_lines
        if line.strip()
        and not re.fullmatch(r"-----(?:BEGIN|END) [A-Z0-9 ]*PRIVATE KEY-----", line.strip())
    ]
    values.update(line for line in material if len(line) >= 16)
    if not endpoint.hostname or not destination or not material:
        raise ValueError("Configure all benchmark connection secrets before auditing evidence")
    return tuple(value.lower().encode() for value in values)


def check_bytes(contents, markers):
    lower = contents.lower()
    if any(marker in lower for marker in markers):
        raise PrivateConnectionInformation(
            "Benchmark evidence contains private connection information"
        )


def redact_connection_diagnostics(evidence, markers):
    if not markers:
        return
    alternatives = []
    for marker in sorted(markers, key=len, reverse=True):
        if marker == marker.translate(None, WHITESPACE):
            # The audit also detects secrets whose bytes are split by whitespace.
            alternatives.append(rb"[ \t\r\n]*".join(re.escape(bytes([byte])) for byte in marker))
        else:
            alternatives.append(re.escape(marker))
    pattern = re.compile(b"|".join(alternatives), re.I)
    for path in evidence.glob("workloads/*/windows/**/*"):
        if path.name in DIAGNOSTIC_FILES and path.is_file() and not path.is_symlink():
            contents = path.read_bytes()
            redacted = pattern.sub(b"[redacted]", contents)
            if redacted != contents:
                path.write_bytes(redacted)


def audit_bytes(stream, markers, *, prefix=b"", copy=None):
    overlap = max(map(len, markers)) - 1
    tail = prefix.lower()
    compact_tail = b""
    check_bytes(tail, markers)
    if copy is not None:
        copy.write(prefix)
    while chunk := stream.read(1024 * 1024):
        if copy is not None:
            copy.write(chunk)
        lower = chunk.lower()
        contents = tail + lower
        check_bytes(contents, markers)
        compact = compact_tail + (prefix + lower).translate(None, WHITESPACE)
        prefix = b""
        check_bytes(compact, markers)
        compact_tail = compact[-overlap:] if overlap else b""
        tail = contents[-overlap:] if overlap else b""


def audit_zip(stream, markers, depth):
    with zipfile.ZipFile(stream) as archive:
        check_bytes(archive.comment, markers)
        for member in archive.infolist():
            check_bytes(member.filename.encode() + member.comment + member.extra, markers)
            with archive.open(member) as data:
                audit_member(member.filename, data, markers, depth + 1)


def audit_stream(stream, markers, *, depth=0):
    if depth > 12:
        raise ValueError("Too many nested compressed evidence files")
    prefix = stream.read(6)
    # Match the gzip magic and the DEFLATE method byte before decoding binary evidence.
    if not prefix.startswith((b"PK\x03\x04", b"PK\x05\x06", b"\x1f\x8b\x08")):
        audit_bytes(stream, markers, prefix=prefix)
        return
    with TemporaryFile() as child:
        audit_bytes(stream, markers, prefix=prefix, copy=child)
        child.seek(0)
        if prefix.startswith(b"PK"):
            audit_zip(child, markers, depth)
        else:
            with gzip.GzipFile(fileobj=child, mode="rb") as data:
                audit_stream(data, markers, depth=depth + 1)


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
    audit_bytes(stream, markers)
    stream.seek(0)
    with tarfile.open(fileobj=stream, mode="r|*") as archive:
        for member in archive:
            check_bytes(member.name.encode(), markers)
            check_bytes(member.linkname.encode(), markers)
            for value in member.pax_headers.values():
                check_bytes(value.encode(), markers)
            if not member.isfile():
                continue
            with archive.extractfile(member) as data:
                try:
                    audit_member(member.name, data, markers, depth + 1)
                except PrivateConnectionInformation as error:
                    # The member name has already passed the same privacy check.
                    raise PrivateConnectionInformation(
                        f"{error} in archive member {member.name!r}"
                    ) from None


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
