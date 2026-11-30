"""Downloads compare file contents and verify the source is looked up on every request."""

import os
import time
from secrets import token_hex

from pytest_bdd import parsers, scenarios, then

from harness.conformance.test_upload import descriptors
from harness.trace import expect_file_reads, trace_position

scenarios("features/download.feature")
MISSING = {"error": "file_not_found"}


def file_path(target, name=None):
    return target.fixtures / "files" / (name or f"dl-{token_hex(10)}.bin")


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
def canonical_or_fresh(target, fixture):
    if fixture.startswith("doc-"):
        path = file_path(target, fixture)
        expected = path.read_bytes()
    else:
        size = {"small": 5217, "medium": 15423, "large": 66601, "largest": 263257, "empty": 0}[
            fixture
        ]
        expected = os.urandom(size)
        path = file_path(target)
        save(path, expected)
    checked_get(target, path, expected)


@then("both responses retain their own tail bytes")
def distinct_tails(target):
    prefix = os.urandom(2500)
    for byte in (b"A", b"B"):
        data = prefix + byte + os.urandom(2499)
        path = file_path(target)
        save(path, data)
        checked_get(target, path, data)


@then(parsers.parse('the "{age}" file returns the original bytes and subsequently its new bytes'))
def replaced_file(target, age):
    before, during = target.download_paths
    path = before if age == "startup" else during
    if age != "startup":
        save(path, os.urandom(66661))
    expected = path.read_bytes()
    checked_get(target, path, expected, record=True)
    if age != "startup":
        checked_get(target, path, expected, record=True)
    replacement = file_path(target)
    current = bytes((expected[0] ^ 1,)) + os.urandom(len(expected) - 1)
    save(replacement, current)
    stat = path.stat()
    os.utime(replacement, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    replacement.replace(path)
    checked_get(target, path, current, record=True)


@then("a missing path starts serving an added file and returns 404 again after removal")
def removed_and_appearing(target):
    path = file_path(target)
    get(target, path).expect_json(404, MISSING)
    expected = os.urandom(67001)
    save(path, expected)
    checked_get(target, path, expected)
    path.unlink()
    get(target, path).expect_json(404, MISSING)


@then("a 64-character ID is served and a 65-character ID is rejected")
def name_length(target):
    stem = "a" + token_hex(31) + "0"
    for extra in ("", "b"):
        path = file_path(target, f"{stem}{extra}.bin")
        save(path, b"abc")
        if extra:
            get(target, path).expect_json(404, MISSING)
        else:
            checked_get(target, path, b"abc")


@then("the previously valid path returns 404 after becoming a link")
def replaced_with_link(target):
    path = file_path(target)
    expected = os.urandom(2048)
    save(path, expected)
    checked_get(target, path, expected)
    path.unlink()
    path.symlink_to("doc-001.bin")
    get(target, path).expect_json(404, MISSING)


@then(
    "nine repeated transfers return the correct bytes and do not retain all eight additional descriptors"
)
def releases_descriptors(target):
    data = os.urandom(4096)
    path = file_path(target)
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
def rejected_name(target, kind):
    nonce = token_hex(10)
    path = file_path(target, f"proof-{nonce}.bin")
    if kind == "uppercase":
        path = file_path(target, f"proof-{nonce}-Invalid.bin")
        save(path, b"private")
    elif kind == "non-bin":
        path = path.with_suffix(".txt")
        save(path, b"private")
    elif kind == "directory":
        path.mkdir()
    elif kind == "outside link":
        outside = target.fixtures / f"private-{nonce}.bin"
        outside.write_bytes(os.urandom(16))
        path.symlink_to(outside)
    get(target, path).expect_json(404, MISSING)


@then(parsers.parse('the "{path}" request gets a client error without the private bytes'))
def rejected_path(target, path):
    name = f"proof-{token_hex(10)}-outside.bin"
    private = token_hex(24).encode("ascii")
    (target.fixtures / name).write_bytes(private)
    response = target.request("GET", path.replace("OUTSIDE", name))
    assert 400 <= response.status < 500
    assert private not in response.body
