"""Downloads compare file contents and verify the source is looked up on every request."""

import hashlib
import os
import time
from secrets import token_hex

import pytest
from pytest_bdd import parsers, scenarios, then

from harness.conformance.test_upload import descriptors
from harness.trace import expect_file_reads, trace_position

scenarios("features/download.feature")
MISSING = {"error": "file_not_found"}


@pytest.fixture(scope="module", autouse=True)
def retain_read_ledger(target, record_testsuite_property):
    yield
    ledger = target.context / "file-reads.tsv"
    if target.trace and ledger.exists():
        record_testsuite_property(
            "file_reads_sha256", hashlib.sha256(ledger.read_bytes()).hexdigest()
        )


def file_path(target, name=None):
    return target.fixtures / "files" / (name or f"dl-{token_hex(10)}.bin")


@pytest.fixture
def scratch_path(target):
    paths = []

    def reserve(path=None):
        path = path or file_path(target)
        if path.exists() or path.is_symlink():
            raise AssertionError(f"Unexpected download fixture {path}")
        paths.append(path)
        return path

    yield reserve
    for path in reversed(paths):
        if path.is_dir() and not path.is_symlink():
            path.rmdir()
        else:
            path.unlink(missing_ok=True)


def save(path, data):
    path.write_bytes(data)
    path.chmod(0o444)


def get(target, path):
    return target.request("GET", f"/files/{path.name}")


def expect_download(response, data):
    response.expect(200)
    response.expect_content(r"application/octet-stream")
    assert response.values("Content-Length") == [str(len(data))]
    assert not response.values("Transfer-Encoding")
    assert response.body == data


def checked_get(target, path, data, *, record=False):
    first_line = trace_position(target.context) if record and target.trace else None
    if record and target.trace:
        assert first_line is not None, "Missing download syscall trace"
    expect_download(get(target, path), data)
    if first_line is not None:
        expect_file_reads(target.context, path, first_line, len(data))


@then(parsers.parse('the "{fixture}" download returns the exact bytes with identity framing'))
def canonical_or_fresh(target, fixture, scratch_path):
    if fixture.startswith("doc-"):
        path = file_path(target, fixture)
        expected = path.read_bytes()
    else:
        size = {"small": 5217, "medium": 15423, "large": 66601, "largest": 263257, "empty": 0}[
            fixture
        ]
        expected = os.urandom(size)
        path = scratch_path()
        save(path, expected)
    checked_get(target, path, expected)


@then("both responses retain their own tail bytes")
def distinct_tails(target, scratch_path):
    prefix = os.urandom(2500)
    for byte in (b"A", b"B"):
        data = prefix + byte + os.urandom(2499)
        path = scratch_path()
        save(path, data)
        checked_get(target, path, data)


@then(parsers.parse('the "{age}" file returns the original bytes and subsequently its new bytes'))
def replaced_file(target, age, scratch_path):
    before, during = target.download_paths
    path = before if age == "startup" else during
    if age != "startup":
        save(scratch_path(path), os.urandom(66661))
    expected = path.read_bytes()
    checked_get(target, path, expected, record=True)
    if age != "startup":
        checked_get(target, path, expected, record=True)
    replacement = scratch_path()
    current = bytes((expected[0] ^ 1,)) + os.urandom(len(expected) - 1)
    save(replacement, current)
    stat = path.stat()
    os.utime(replacement, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    backup = None
    if age == "startup":
        backup = scratch_path()
        backup.hardlink_to(path)
    try:
        replacement.replace(path)
        checked_get(target, path, current, record=True)
    finally:
        if backup is not None:
            backup.replace(path)


@then("a missing path starts serving an added file and returns 404 again after removal")
def removed_and_appearing(target, scratch_path):
    path = scratch_path()
    get(target, path).expect_json(404, MISSING)
    expected = os.urandom(67001)
    save(path, expected)
    checked_get(target, path, expected)
    path.unlink()
    get(target, path).expect_json(404, MISSING)


@then("a 64-character ID is served and a 65-character ID is rejected")
def name_length(target, scratch_path):
    stem = "a" + token_hex(31) + "0"
    for extra in ("", "b"):
        path = scratch_path(file_path(target, f"{stem}{extra}.bin"))
        save(path, b"abc")
        if extra:
            get(target, path).expect_json(404, MISSING)
        else:
            checked_get(target, path, b"abc")


@then("the previously valid path returns 404 after becoming a link")
def replaced_with_link(target, scratch_path):
    path = scratch_path()
    expected = os.urandom(2048)
    save(path, expected)
    checked_get(target, path, expected)
    path.unlink()
    path.symlink_to("doc-001.bin")
    get(target, path).expect_json(404, MISSING)


@then(
    "nine repeated transfers return the correct bytes and do not retain all eight additional descriptors"
)
def releases_descriptors(target, scratch_path):
    data = os.urandom(4096)
    path = scratch_path()
    save(path, data)
    checked_get(target, path, data)
    initial = descriptors(target.pid, path)
    for _ in range(8):
        checked_get(target, path, data)
    deadline = time.monotonic() + 3
    while descriptors(target.pid, path) - initial >= 8:
        assert time.monotonic() < deadline, "Eight additional file descriptors remained open"
        time.sleep(0.1)


@then(parsers.parse('the "{kind}" fixture gets 404 file_not_found'))
def rejected_name(target, kind, scratch_path):
    nonce = token_hex(10)
    path = file_path(target, f"proof-{nonce}.bin")
    if kind == "uppercase":
        path = scratch_path(file_path(target, f"proof-{nonce}-Invalid.bin"))
        save(path, b"private")
    elif kind == "non-bin":
        path = scratch_path(path.with_suffix(".txt"))
        save(path, b"private")
    elif kind == "directory":
        scratch_path(path).mkdir()
    elif kind == "outside link":
        outside = scratch_path(target.fixtures / f"private-{nonce}.bin")
        outside.write_bytes(os.urandom(16))
        scratch_path(path).symlink_to(outside)
    get(target, path).expect_json(404, MISSING)


@then(parsers.parse('the "{path}" request gets a client error without the private bytes'))
def rejected_path(target, path, scratch_path):
    name = f"proof-{token_hex(10)}-outside.bin"
    private = token_hex(24).encode("ascii")
    scratch_path(target.fixtures / name).write_bytes(private)
    response = target.request("GET", path.replace("OUTSIDE", name))
    assert 400 <= response.status < 500
    assert private not in response.body
