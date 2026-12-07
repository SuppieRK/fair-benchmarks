"""Multipart probes for HTTP replies, persisted bytes, and native spool cleanup."""

import hashlib
import os
import re
import signal
import socket
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory

import pytest
from pytest_bdd import parsers, scenarios, then, when

from harness.http import assert_json
from harness.multipart import BOUNDARY, multipart
from harness.target_isolation import workload_command

scenarios("features/upload.feature")
MAX_FILE = 16 * 1024 * 1024
MEDIA = f"multipart/form-data; boundary={BOUNDARY}"
BINARY = b"\x00\n\xffB"
PATTERN = bytes((31 * i + 17) % 256 for i in range(256))
INVALID = {"error": "invalid_upload"}
EXISTS = {"error": "document_exists"}
LARGE = {"error": "body_too_large"}


def pattern(size):
    blocks, remainder = divmod(size, len(PATTERN))
    return PATTERN * blocks + PATTERN[:remainder]


def document():
    return "doc-" + token_hex(8)


def send(target, body, media=MEDIA, *, chunked=False):
    if chunked and isinstance(body, bytes):
        payload = body
        body = (payload[begin : begin + 65536] for begin in range(0, len(payload), 65536))
    return target.request(
        "POST", "/uploads", body, (("Content-Type", media),), chunked=chunked, timeout=15
    )


def uploaded(target, name, data):
    path = target.uploads / f"{name}.bin"
    assert path.is_file(), f"Missing upload: {path.name}"
    assert not path.is_symlink(), f"Upload is a symbolic link: {path.name}"
    assert path.read_bytes() == data, f"Upload {name} has different bytes"
    return path


def receipt(target, response, name, data, records):
    response.expect_json(
        201, {"id": name, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    )
    uploaded(target, name, data)
    records[name] = data


def names(directory):
    return {entry.name for entry in directory.iterdir()}


def contains_marker(directory, marker):
    for path in directory.rglob("*"):
        try:
            if path.is_file() and marker in path.read_bytes():
                return True
        except FileNotFoundError:
            continue
    return False


def spool_clean(target, marker, seconds=5):
    deadline = time.monotonic() + seconds
    while contains_marker(target.spool, marker):
        assert time.monotonic() < deadline, "The spool still contains rejected upload bytes"
        time.sleep(0.05)


def descriptors(pid, path, *, writable=False):
    proc = Path(f"/proc/{pid}")
    expected = path.stat()
    matches = 0
    for descriptor in (proc / "fd").iterdir():
        try:
            actual = descriptor.stat()
            if (actual.st_dev, actual.st_ino) != (expected.st_dev, expected.st_ino):
                continue
            if writable:
                info = (proc / "fdinfo" / descriptor.name).read_text()
                flags = re.search(r"^flags:\s+([0-7]+)$", info, re.MULTILINE)
                assert flags, f"Missing open flags for descriptor {descriptor.name}"
                if int(flags[1], 8) & os.O_ACCMODE == os.O_RDONLY:
                    continue
            matches += 1
        except FileNotFoundError:
            continue
    return matches


@pytest.fixture(scope="module")
def records():
    return {}


@pytest.fixture(scope="module")
def interruptions():
    return {}


@when(
    parsers.parse('I upload the "{fixture}" file with the "{variant}" multipart form'),
    target_fixture="upload",
)
def upload_file(target, fixture, variant):
    data = {"text": b"abc", "binary": BINARY, "empty": b""}.get(fixture)
    if fixture == "fresh":
        data = os.urandom(10003)
    elif data is None:
        data = pattern(int(fixture))
    name = document()
    boundary = {"text": "bench-a", "binary": "bench-b"}.get(fixture, BOUNDARY)
    return (
        send(
            target,
            multipart(name, data, variant, boundary=boundary),
            f"multipart/form-data; boundary={boundary}",
        ),
        name,
        data,
    )


@then("the service returns the length and SHA-256 digest and the file exists with its exact bytes")
def upload_receipt(target, upload, records):
    receipt(target, *upload, records)


@then("the published file has no staging name or writable descriptor")
def no_staged_file(target, upload):
    _, name, data = upload
    path = uploaded(target, name, data)
    assert not any(entry.is_file() and entry.samefile(path) for entry in target.spool.rglob("*"))
    assert not descriptors(target.pid, path, writable=True)


@then("two equal-length requests with different filename and file lengths store their own bytes")
def equal_wire_lengths(target, records):
    first, second = document(), document()
    first_body = multipart(first, BINARY, filename="sample.bin")
    second_body = multipart(second, b"abc", filename="samples.bin")
    assert len(first_body) == len(second_body)
    receipt(target, send(target, first_body), first, BINARY, records)
    receipt(target, send(target, second_body), second, b"abc", records)


@then("routing an alternate spelling of the upload path preserves the receipt and stored bytes")
def upload_route_spellings(target, records):
    for path in ("/uploads/", "/%75ploads"):
        name = document()
        before = names(target.uploads)
        probe = target.request("POST", path, b"", (("Content-Type", "text/plain"),))
        result = target.request("POST", path, multipart(name, BINARY), (("Content-Type", MEDIA),))
        if probe.status == 415:
            receipt(target, result, name, BINARY, records)
        else:
            assert probe.status in {301, 302, 307, 308, 404}
            assert result.status == probe.status
            assert names(target.uploads) == before


@then("two equal-size files with the same first 64 KiB store their distinct tails")
def distinct_tails(target, records):
    prefix = os.urandom(65536)
    for tail in (b"A" + os.urandom(4096), b"B" + os.urandom(4096)):
        name, data = document(), prefix + tail
        receipt(target, send(target, multipart(name, data)), name, data, records)


@then("the complete fragmented ID names the uploaded file")
def fragmented_document(target, records):
    name = "fragmented-document-" + token_hex(22)
    body = multipart(name, BINARY)
    split = body.index(name.encode("ascii")) + 24

    def chunks():
        yield body[:split]
        time.sleep(0.25)
        yield body[split:]

    receipt(target, send(target, chunks(), chunked=True), name, BINARY, records)


@then("a padded multipart boundary split across HTTP chunks preserves the file")
def padded_boundary(target, records):
    name = document()
    delimiter = b"\r\n--" + BOUNDARY.encode()
    body = multipart(name, BINARY).replace(delimiter + b"\r\n", delimiter + b" \t\r\n")
    split = body.index(delimiter + b" \t") + len(delimiter) + 1
    receipt(target, send(target, (body[:split], body[split:]), chunked=True), name, BINARY, records)


@when(parsers.parse('I send the "{variant}" multipart request'), target_fixture="rejected")
def invalid_multipart(target, variant):
    name = {"invalid-id": "Bad ID", "id-suffix": "doc_ID"}.get(variant, document())
    media = {
        "wrong-boundary": "multipart/form-data; boundary=wrong-boundary",
        "missing-boundary": "multipart/form-data",
        "empty-parameter": "multipart/form-data; boundary=",
        "empty-boundary": 'multipart/form-data; boundary=""',
        "unclosed-boundary": f'multipart/form-data; boundary="{BOUNDARY}',
        "unsupported-media": "application/octet-stream",
    }.get(variant, MEDIA)
    before = names(target.uploads)
    data = pattern(MAX_FILE + 1) if variant == "overlong-file" else BINARY
    return send(target, multipart(name, data, variant), media), before


@then(parsers.parse('it is rejected with {status:d} "{error}" and leaves the directory unchanged'))
def rejected_without_write(target, rejected, status, error):
    response, before = rejected
    response.expect_json(status, {"error": error})
    assert names(target.uploads) == before


@then("a late duplicate document ID rejects the request and removes its staging data")
def late_duplicate(target):
    marker = token_hex(32).encode("ascii")
    before = names(target.uploads)
    data = marker + pattern(65537)
    send(target, multipart(document(), data, "file-first-duplicate-id")).expect_json(400, INVALID)
    assert names(target.uploads) == before
    spool_clean(target, marker)


@then(
    parsers.parse(
        "a {disposition} part after a spooled file rejects the upload and removes its staging data"
    )
)
def late_invalid_part(target, disposition):
    marker = token_hex(32).encode("ascii")
    before = names(target.uploads)
    data = marker + pattern(512 * 1024)
    replacement = {"nameless": b"", "malformed": b"; name"}[disposition]
    body = multipart(document(), data, "binary-first").replace(
        b'; name="documentId"', replacement, 1
    )
    send(target, body).expect_json(400, INVALID)
    assert names(target.uploads) == before
    spool_clean(target, marker)


@when(
    parsers.parse("I send a {size:d}-byte multipart request using {framing}"),
    target_fixture="boundary_request",
)
def at_body_boundary(target, size, framing):
    name, data = document(), pattern(MAX_FILE)
    body = multipart(name, data)
    body += b" " * (size - len(body))
    assert len(body) == size
    before = names(target.uploads)
    return send(target, body, chunked=(framing == "chunked")), name, data, before


@then(
    parsers.parse(
        "the upload body boundary returns {status:d} and publishes a file only on success"
    )
)
def body_boundary_receipt(target, boundary_request, records, status):
    response, name, data, before = boundary_request
    if status == 201:
        receipt(target, response, name, data, records)
    else:
        response.expect_json(413, LARGE)
        assert names(target.uploads) == before


@then("a replacement is rejected without modifying the saved file or retaining staged bytes")
def duplicate(target, records):
    name = document()
    marker = token_hex(32).encode("ascii")
    receipt(target, send(target, multipart(name, BINARY)), name, BINARY, records)
    send(target, multipart(name, marker)).expect_json(409, EXISTS)
    uploaded(target, name, BINARY)
    spool_clean(target, marker)


@then("the winning request's receipt and bytes agree and the other request gets 409")
def concurrent_duplicates(target, records):
    name = document()
    bodies = (b"abc", BINARY)
    with ThreadPoolExecutor(2) as pool:
        responses = list(pool.map(lambda data: send(target, multipart(name, data)), bodies))
    assert sorted(response.status for response in responses) == [201, 409]
    for response, body in zip(responses, bodies, strict=True):
        if response.status == 201:
            receipt(target, response, name, body, records)
        else:
            response.expect_json(409, EXISTS)


def interrupt(target, name, marker, *, after_boundary):
    body = multipart(name, marker + pattern(65537))
    if after_boundary:
        body += b"first epilogue line\r\nsecond epilogue line\r\n"
    length = len(body) + 64 if after_boundary else len(body)
    chunk = body if after_boundary else body[:-64]
    head = (
        f"POST /uploads HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: {MEDIA}\r\n"
        f"Content-Length: {length}\r\nConnection: close\r\n\r\n"
    )
    with socket.create_connection(("127.0.0.1", target.port), timeout=3) as connection:
        connection.sendall(head.encode("ascii") + chunk)
        connection.settimeout(0.25)
        with connection.makefile("rb", buffering=0) as response:
            try:
                return response.readline(256)
            except TimeoutError:
                return b""


@when("two clients disconnect during the file and after its closing boundary respectively")
def disconnects(target, interruptions):
    interrupted = [(document(), token_hex(32).encode("ascii")) for _ in range(2)]
    interruptions.update(before=names(target.uploads), uploads=interrupted)
    with ThreadPoolExecutor(2) as pool:
        file = pool.submit(interrupt, target, *interrupted[0], after_boundary=False)
        epilogue = pool.submit(interrupt, target, *interrupted[1], after_boundary=True)
        interruptions.update(
            replies=(file.result(), epilogue.result()), deadline=time.monotonic() + 5
        )


@then("neither receives an early success response")
def no_premature_success(interruptions):
    for line in interruptions["replies"]:
        assert not re.match(rb"HTTP/\S+ 2\d\d(?: |$)", line), line


@then("neither incomplete request publishes a file or leaves staged bytes")
def no_interrupted_file(target, interruptions, records):
    if not interruptions:
        disconnects(target, interruptions)
        no_premature_success(interruptions)
    deadline = interruptions["deadline"]
    allowed = interruptions["before"] | {f"{name}.bin" for name in records}
    for name, marker in interruptions["uploads"]:
        spool_clean(target, marker, seconds=max(0, deadline - time.monotonic()))
        assert not (target.uploads / f"{name}.bin").exists()
    time.sleep(max(0, deadline - time.monotonic()))
    assert names(target.uploads) == allowed
    for _, marker in interruptions["uploads"]:
        spool_clean(target, marker, seconds=0)


@when("the application restarts after accepting a file", target_fixture="restart_id")
def restart_after_upload(target, records, measurement):
    if measurement:
        pytest.skip("The measurement process stays running after preflight")
    name = document()
    receipt(target, send(target, multipart(name, BINARY, "binary-first")), name, BINARY, records)
    previous = target.pid
    target.restart()
    assert target.pid != previous
    return name


@then("all acknowledged files still contain their original bytes")
def files_survive_restart(target, records):
    for name, body in records.items():
        uploaded(target, name, body)


@then("replacing the pre-restart ID gets 409 and preserves the original")
def reject_after_restart(target, restart_id):
    send(target, multipart(restart_id, b"abc")).expect_json(409, EXISTS)
    uploaded(target, restart_id, BINARY)


@then(
    "after killing a process mid-upload, its replacement discards staged bytes and accepts a retry"
)
def recover_after_kill(target, records, measurement):
    if measurement:
        pytest.skip("Only the untimed verifier restarts the serving process")
    # Flush coverage and release existing writers before exercising an abrupt process death.
    target.restart()
    name = document()
    marker = token_hex(32).encode("ascii")
    payload = marker * 65536
    body = multipart(name, payload, "binary-first")
    with socket.create_connection(("127.0.0.1", target.port), timeout=10) as client:
        client.sendall(
            f"POST /uploads HTTP/1.1\r\nHost: localhost\r\nContent-Type: {MEDIA}\r\n"
            f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
        )
        client.sendall(body[: len(payload) // 2])
        deadline = time.monotonic() + 8
        while not contains_marker(target.spool, marker):
            assert time.monotonic() < deadline, "No incomplete part reached the launch spool"
            time.sleep(0.02)
        os.killpg(target.pid, signal.SIGKILL)
        target.process.wait(timeout=10)
        target.stop()
    target.launch()
    assert not contains_marker(target.spool, marker), "Dead writer left staged bytes"
    assert not (target.uploads / f"{name}.bin").exists()
    receipt(target, send(target, multipart(name, BINARY)), name, BINARY, records)
    files_survive_restart(target, records)


def java_storage_check(target, name, mode):
    command = target.adapter.command
    with TemporaryDirectory(prefix="storage-check-", dir=target.context) as directory:
        spool = Path(directory)
        probe = [
            command[0],
            f"-Duser.home={spool}",
            f"-Djava.io.tmpdir={spool}",
            "-cp",
            command[command.index("-cp") + 1],
            Path(__file__).parent / "fixtures/VerifyUploadStorage.java",
            target.uploads,
            name,
            mode,
        ]
        return subprocess.run(
            workload_command(probe, (spool,)),
            env={
                "PATH": os.defpath,
                "HOME": directory,
                "TMPDIR": directory,
                "BENCH_SPOOL_DIR": directory,
            },
            timeout=20,
            check=False,
        ).returncode


def test_interrupted_java_copy_can_retry_on_fresh_process(target, records, measurement):
    if target.adapter.adapter.language != "java" or measurement:
        pytest.skip("Exercises the shared Java storage implementation during untimed conformance")
    name = document()
    assert java_storage_check(target, name, "halt") == 42
    assert not (target.uploads / f"{name}.bin").exists()
    receipt(target, send(target, multipart(name, BINARY)), name, BINARY, records)


def test_failed_java_input_close_and_spool_cleanup_leave_the_original_error(target, measurement):
    if target.adapter.adapter.language != "java" or measurement:
        pytest.skip("Exercises the shared Java storage implementation during untimed conformance")
    name = document()
    assert java_storage_check(target, name, "failed-close") == 0
    assert not (target.uploads / f"{name}.bin").exists()


def test_receipt_must_be_one_document():
    with pytest.raises(ValueError):
        assert_json(
            b'{"id":"doc-001","bytes":3}\n{"sha256":"abc"}',
            {"id": "doc-001", "bytes": 3, "sha256": "abc"},
        )
