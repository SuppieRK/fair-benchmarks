"""Exercise the conformance client against independent server frames."""

import base64
import hashlib
import select
import socket
import struct
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from harness.conformance.websocket_transport import WireSocket, quiet


@pytest.fixture
def connection():
    client, server = socket.socketpair()
    with client, server:
        server.settimeout(1)
        client.settimeout(1)
        peer = WireSocket.__new__(WireSocket)
        peer.socket = client
        yield peer, server


def server_handshake(server, fields):
    with server.makefile("rb") as stream:
        request = list(iter(stream.readline, b"\r\n"))
    key = next(line.split(b":", 1)[1].strip() for line in request if b"Sec-WebSocket-Key:" in line)
    proof = hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11", usedforsecurity=False)
    server.sendall(
        b"HTTP/1.1 101 Switching Protocols\r\n"
        + fields
        + b"Sec-WebSocket-Accept: "
        + base64.b64encode(proof.digest())
        + b"\r\n\r\n"
    )


@pytest.mark.parametrize(
    ("fields", "valid"),
    [
        (b"Upgrade: WebSocket\r\nConnection: keep-alive\r\nConnection: upGRADE\r\n", True),
        (b"Upgrade: websocket\r\nConnection: x-upgrade\r\n", False),
        (b"Upgrade: other\r\nConnection: upgrade\r\n", False),
        (b"Connection: Upgrade\r\n", False),
    ],
)
def test_upgrade_negotiation(connection, fields, valid):
    peer, server = connection
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(server_handshake, server, fields)
        if valid:
            peer.upgrade(1234)
        else:
            with pytest.raises(AssertionError, match="header"):
                peer.upgrade(1234)
        future.result()


def test_control_frames_preserve_quiet_and_echo_ping(connection):
    peer, server = connection
    server.sendall(b"\x89\x02ok\x8a\x01!")
    quiet(0.03, peer)
    with server.makefile("rb") as stream:
        assert stream.read(2) == b"\x8a\x82"
        mask = stream.read(4)
        assert bytes(byte ^ mask[i] for i, byte in enumerate(stream.read(2))) == b"ok"
    server.sendall(b"\x81\x02{}")
    with pytest.raises(AssertionError, match="quiet"):
        quiet(1, peer)


def test_quiet_finishes_started_ping_and_leaves_later_application_frame(connection):
    peer, server = connection
    server.sendall(b"\x89")
    with ThreadPoolExecutor(1) as pool:

        def finish():
            deadline = time.monotonic() + 2
            while select.select([peer.socket], [], [], 0)[0]:
                assert time.monotonic() < deadline, "Client never read the start of the Ping"
                time.sleep(0.001)
            time.sleep(0.06)
            server.sendall(b"\x02ok\x81\x02{}")

        future = pool.submit(finish)
        quiet(0.02, peer)
        future.result()
    assert server.recv(2) == b"\x8a\x82"
    assert peer.receive_json() == {}


def test_partial_ping_does_not_hide_another_peers_application_frame(connection):
    peer, server = connection
    server.sendall(b"\x89")
    second_client, second_server = socket.socketpair()
    with second_client, second_server:
        other = WireSocket.__new__(WireSocket)
        other.socket = second_client
        second_server.sendall(b"\x81\x02{}")
        with pytest.raises(AssertionError, match="Unexpected server frame"):
            quiet(0.1, peer, other)


@pytest.mark.parametrize("close", [False, True])
def test_unfinished_quiet_control_fails_on_eof_or_deadline(connection, close, monkeypatch):
    from harness.conformance import websocket_transport

    peer, server = connection
    monkeypatch.setattr(websocket_transport, "CONTROL_COMPLETION_SECONDS", 0.05, raising=False)
    server.sendall(b"\x89\x04a")
    if close:
        server.shutdown(socket.SHUT_WR)
    with pytest.raises(AssertionError, match="ended|Incomplete"):
        quiet(0.01, peer)


@pytest.mark.parametrize("fragmented", [False, True])
def test_large_serialized_delivery_checks_decoded_fields(connection, fragmented):
    peer, server = connection
    text = ">" * 5460
    body = b'{"payload":"' + b"\\u003e" * len(text) + b'"}'
    assert len(body) > 32768
    if fragmented:
        server.sendall(b"\x01\x05" + body[:5] + b"\x8a\x00")
        body = body[5:]
    server.sendall(struct.pack("!BBH", 128 if fragmented else 129, 126, len(body)) + body)
    assert peer.receive_json() == {"payload": text}


def test_receive_limit_counts_fragments_together(connection):
    peer, server = connection
    data = b" " * 16384
    frame = struct.pack("!BH", 126, len(data)) + data
    with ThreadPoolExecutor(1) as pool:

        def write():
            server.sendall(b"\x01" + frame + (b"\x00" + frame) * 7 + b"\x80\x01a")

        future = pool.submit(write)
        with pytest.raises(AssertionError, match="Oversized response"):
            peer.receive_json()
        future.result()
