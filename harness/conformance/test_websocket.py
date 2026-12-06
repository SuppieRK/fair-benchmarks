"""Exercise independent room sessions concurrently on one adapter."""

import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from functools import partial
from pathlib import Path
from secrets import token_hex

import pytest
from pytest_bdd import parsers, scenarios, then

from harness.conformance.websocket_transport import (
    WebSocketClosed,
    WireSocket,
    multibyte_text_limit,
    pressure,
    quiet,
    text_limits,
)

scenarios("features/websocket.feature")
INVALID = {"type": "error", "code": "invalid_message"}
SUBSCRIBED = {"type": "error", "code": "publisher_must_be_unsubscribed"}


class RoomSession:
    def __init__(self, port, stack):
        self.port = port
        self.stack = stack
        self.peers = []
        prefix = "room-" + token_hex(8)
        self.alpha = prefix
        self.beta = prefix + "-next"

    def connect(self, room=None):
        peer = self.stack.enter_context(closing(WireSocket(self.port)))
        self.peers.append(peer)
        if room:
            peer.subscribe(room)
        return peer

    def quiet(self):
        quiet(1, *self.peers)

    def close(self, peer, *, graceful):
        if graceful:
            peer.close_normally()
        else:
            peer.close()
        self.peers.remove(peer)


def push(publisher, room, id_, payload):
    publisher.send_json({"type": "publish", "room": room, "id": id_, "payload": payload})
    return publisher.receive_json()


def expect_delivery(peer, room, id_, payload):
    assert peer.receive_json() == {"type": "message", "room": room, "id": id_, "payload": payload}


def expect_ack(actual, id_, count):
    assert type(actual.get("recipients")) is int
    assert actual == {"type": "published", "id": id_, "recipients": count}


def publish(publisher, room, id_, payload, *peers):
    expect_ack(push(publisher, room, id_, payload), id_, len(peers))
    for peer in peers:
        expect_delivery(peer, room, id_, payload)


def fanout(session):
    a, b = session.connect(session.alpha), session.connect(session.alpha)
    c = session.connect(session.beta)
    session.connect()
    publisher = session.connect()
    a.subscribe(session.alpha)
    a.send_json({"type": "subscribe", "room": session.beta})
    assert a.receive_json() == {"type": "error", "code": "already_subscribed"}
    publish(publisher, session.alpha, "msg-1", "hello", a, b)
    publish(publisher, session.beta, "msg-2", "", c)
    publish(publisher, f"empty-{token_hex(8)}", "msg-3", "zero recipients")
    assert push(b, session.alpha, "forbidden", "blocked") == SUBSCRIBED
    session.quiet()


def join_snapshot(session):
    publisher, joining = session.connect(), session.connect()
    c = session.connect(session.beta)
    b, a = session.connect(session.alpha), session.connect(session.alpha)
    prefix = " " * 2048 + f'quoted "{token_hex(12)}" \\ tail-'
    first, second = prefix + "a", prefix + "b"
    publish(joining, session.beta, "before-joining", second, c)
    expect_ack(push(publisher, session.alpha, "original", first), "original", 2)
    joining.subscribe(session.alpha)
    expect_delivery(a, session.alpha, "original", first)
    expect_delivery(b, session.alpha, "original", first)
    publish(publisher, session.beta, "other-tail", second, c)
    publish(publisher, session.alpha, "after-joining", second, a, b, joining)
    publish(publisher, session.beta, "other-room", first, c)
    assert push(joining, session.alpha, "blocked", second) == SUBSCRIBED
    session.quiet()


def disconnect(session, *, graceful):
    a, b = session.connect(session.alpha), session.connect(session.alpha)
    c = session.connect(session.beta)
    session.connect()
    publisher = session.connect()
    publish(publisher, session.alpha, "before-close", "both members", a, b)
    session.close(b, graceful=graceful)
    deadline = time.monotonic() + 5
    for attempt in range(50):
        assert time.monotonic() < deadline, "Disconnected peer remained in the room"
        event = f"probe-{attempt}"
        ack = push(publisher, session.alpha, event, "probe")
        count = ack.get("recipients")
        assert count in (1, 2)
        expect_ack(ack, event, count)
        expect_delivery(a, session.alpha, event, "probe")
        if count == 1:
            break
        time.sleep(0.1)
    else:
        raise AssertionError("Disconnected peer remained in the room")
    new = session.connect(session.beta)
    publish(publisher, session.alpha, "after-close", "remaining member", a)
    publish(publisher, session.beta, "new-room", "new membership", c, new)
    session.quiet()


def invalid_json(session):
    subscriber, publisher = session.connect(session.alpha), session.connect()
    cases = Path(__file__).with_name("websocket_invalid_messages.tsv")
    for line in cases.read_bytes().splitlines():
        description, raw = line.split(b"\t", 1)
        subscriber.send_frame(1, raw)
        assert subscriber.receive_json() == INVALID, description.decode()
    publisher.send_json({"type": "publish", "room": session.alpha, "id": "bad"})
    assert publisher.receive_json() == INVALID
    publish(publisher, session.alpha, "keep-membership", "still subscribed", subscriber)
    session.quiet()


def payload_limits(session):
    subscriber, publisher = session.connect(session.alpha), session.connect()
    printable_ascii = "".join(chr(codepoint) for codepoint in range(0x20, 0x7F))
    payload = printable_ascii.rjust(16384)
    publish(publisher, session.alpha, "max-payload", payload, subscriber)
    assert push(publisher, session.alpha, "bad-size", payload + " ") == INVALID
    assert push(publisher, session.alpha, "bad-character", payload[:-1] + "\x7f") == INVALID
    session.quiet()


def escaped_delivery(session):
    subscriber, publisher = session.connect(session.alpha), session.connect()
    # Servers can choose a six-byte Unicode escape for every one of these printable characters.
    publish(publisher, session.alpha, "escaped", "<>&/" * 4096, subscriber)
    session.quiet()


def empty_room(session):
    publisher = session.connect()
    session.connect()
    room = "empty-" + token_hex(29)
    assert push(publisher, "empty/room", "bad-room", "valid payload") == INVALID
    assert push(publisher, room + "0", "bad-room-65", "valid payload") == INVALID
    assert push(publisher, room, "bad-payload", "line\nfeed") == INVALID
    publish(publisher, room, "accepted", "any payload")
    session.quiet()


def publisher_ids(session):
    member, publisher = session.connect(session.alpha), session.connect()
    publish(publisher, session.alpha, "1" * 64, "valid 64-character ID", member)
    assert push(publisher, session.alpha, "bad/id", "invalid ID") == INVALID
    assert push(publisher, session.alpha, "1" * 65, "invalid ID") == INVALID
    publisher.send_json(
        {"type": "publish", "room": session.alpha, "id": "bad", "payload": "", "extra": 0}
    )
    assert publisher.receive_json() == INVALID
    assert push(publisher, session.alpha, "bad-payload", " " * 8191 + "\t" + " " * 8192) == INVALID
    publish(publisher, session.alpha, "after-errors", "still subscribed", member)
    session.quiet()


def binary_frame(session):
    peer = session.connect()
    message = b'{"type":"publish","room":"opcode-test","id":"same-bytes","payload":"hello"}'
    peer.send_frame(1, message)
    expect_ack(peer.receive_json(), "same-bytes", 0)
    peer.send_frame(2, message)
    with pytest.raises(WebSocketClosed) as error:
        peer.receive_json()
    assert error.value.code == 1003


def room_probe(port, check):
    with ExitStack() as stack:
        check(RoomSession(port, stack))


@pytest.fixture(scope="module")
def sessions(target):
    checks = {
        "fan-out": fanout,
        "join snapshot": join_snapshot,
        "normal close": partial(disconnect, graceful=True),
        "TCP disconnect": partial(disconnect, graceful=False),
        "invalid JSON": invalid_json,
        "payload limits": payload_limits,
        "escaped delivery": escaped_delivery,
        "empty room": empty_room,
        "publisher IDs": publisher_ids,
        "binary": binary_frame,
    }
    with ThreadPoolExecutor(6) as pool:
        futures = {
            name: pool.submit(room_probe, target.port, check) for name, check in checks.items()
        }
        futures.update(
            {
                "single frame": pool.submit(text_limits, target.port, "single-frame"),
                "fragmented": pool.submit(text_limits, target.port, "fragmented"),
                "multibyte": pool.submit(multibyte_text_limit, target.port),
                "backpressure": pool.submit(pressure, target.port),
            }
        )
        yield futures


@then(parsers.parse('the "{name}" session follows the room contract without extra frames'))
def verify_session(sessions, name):
    sessions[name].result()
