"""HTTP/1.1 clients and shared response assertions."""

import json
import re
from contextlib import closing
from dataclasses import dataclass
from http.client import HTTPConnection


@dataclass(frozen=True)
class Response:
    status: int
    headers: tuple
    body: bytes

    def values(self, name):
        return [value for field, value in self.headers if field.lower() == name.lower()]

    def expect(self, status):
        assert self.status == status, (
            f"Expected HTTP {status}, got {self.status}: {self.body[:256]!r}"
        )

    def expect_content(self, media):
        values = self.values("Content-Type")
        assert len(values) == 1 and re.fullmatch(media, values[0], re.IGNORECASE), values
        assert self.values("Cache-Control") == ["no-store"]
        assert not self.values("Content-Encoding")

    def expect_json(self, status, expected):
        self.expect(status)
        self.expect_content(r"application/json(?:\s*;\s*charset=utf-8)?")
        assert_json(self.body, expected)


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        assert key not in result, f"Duplicate JSON property: {key!r}"
        result[key] = value
    return result


def assert_json(payload, expected):
    value = json.loads(payload.decode("utf-8"), object_pairs_hook=unique_object)
    # Comparing canonical encodings distinguishes booleans, integers and floats.
    assert json.dumps(value, sort_keys=True) == json.dumps(expected, sort_keys=True), (
        f"Expected {expected!r}, got {repr(value)[:600]}"
    )


def exchange(connection, method, path, body=None, headers=(), *, chunked=False):
    connection.putrequest(method, path, skip_accept_encoding=True)
    connection.putheader("Accept-Encoding", "identity")
    if chunked:
        connection.putheader("Transfer-Encoding", "chunked")
    elif isinstance(body, bytes):
        connection.putheader("Content-Length", str(len(body)))
    for name, value in headers:
        connection.putheader(name, value)
    try:
        connection.endheaders(body, encode_chunked=chunked)
    except BrokenPipeError, ConnectionResetError:
        # A server can send a rejection and close the input before a large body finishes.
        if body is None:
            raise
    with closing(connection.getresponse()) as response:
        return Response(response.status, tuple(response.getheaders()), response.read())


def request(port, method, path, body=None, headers=(), *, chunked=False, timeout=5):
    with closing(HTTPConnection("127.0.0.1", port, timeout=timeout)) as connection:
        try:
            return exchange(connection, method, path, body, headers, chunked=chunked)
        except (OSError, EOFError) as error:
            raise AssertionError(f"{method} {path}: {error}") from error
