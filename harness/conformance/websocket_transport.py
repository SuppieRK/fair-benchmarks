"""Wire-level probes for exact text sizes, fragmentation, and a small TCP receive window."""

import base64
import hashlib
import json
import os
import select
import socket
import struct
import sys
import time
from contextlib import ExitStack, closing

# A legal 16 KiB printable-ASCII payload can use six JSON wire bytes per character.
MAX_SERVER_MESSAGE = 128 * 1024
CONTROL_COMPLETION_SECONDS = 1.0


class WebSocketClosed(Exception):
    def __init__(self, code):
        super().__init__(f"WebSocket closed with {code}")
        self.code = code


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def unique_object(pairs):
    value = {}
    for key, item in pairs:
        require(key not in value, f"Duplicate JSON property {key}")
        value[key] = item
    return value


class WireSocket:
    def __init__(self, port, receive_window=None):
        self.socket = socket.socket()
        self.socket.settimeout(5)
        try:
            if receive_window is not None:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, receive_window)
                if hasattr(socket, "TCP_WINDOW_CLAMP"):
                    self.socket.setsockopt(
                        socket.IPPROTO_TCP, socket.TCP_WINDOW_CLAMP, receive_window
                    )
            self.socket.connect(("127.0.0.1", port))
            self.upgrade(port)
        except BaseException:
            self.close()
            raise

    def upgrade(self, port):
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        self.socket.sendall(
            (
                f"GET /ws HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: Upgrade\r\n"
                f"Upgrade: websocket\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Key: {key}\r\n\r\n"
            ).encode("ascii")
        )
        # Disable read-ahead so the socket stays silent when a complete response has been consumed.
        with self.socket.makefile("rb", buffering=0) as headers_input:
            status = headers_input.readline().split()
            require(len(status) >= 2 and status[1] == b"101", f"Expected upgrade, got {status!r}")
            headers = {}
            while (line := headers_input.readline()) != b"\r\n":
                require(bool(line), "Incomplete upgrade headers")
                name, value = line.split(b":", 1)
                headers.setdefault(name.lower(), []).append(value.strip())
        require(
            [value.lower() for value in headers.get(b"upgrade", ())] == [b"websocket"],
            "Invalid Upgrade header",
        )
        tokens = {
            token.strip().lower()
            for value in headers.get(b"connection", ())
            for token in value.split(b",")
        }
        require(b"upgrade" in tokens, "Invalid Connection header")
        # RFC 6455 requires SHA-1 for this public protocol challenge.
        challenge = (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")
        checksum = hashlib.sha1(challenge, usedforsecurity=False).digest()
        require(
            headers.get(b"sec-websocket-accept") == [base64.b64encode(checksum)],
            "Incorrect upgrade proof",
        )
        require(
            b"sec-websocket-extensions" not in headers and b"sec-websocket-protocol" not in headers,
            "Unexpected extension or subprotocol",
        )

    def send_frame(self, opcode, payload, final=True):
        mask = os.urandom(4)
        size = len(payload)
        first = (128 if final else 0) | opcode
        header = bytes((first, 128 | size)) if size < 126 else struct.pack("!BBH", first, 254, size)
        masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        self.socket.sendall(header + mask + masked)

    def send_json(self, value):
        self.send_frame(1, json.dumps(value, separators=(",", ":")).encode("utf-8"))

    def read_exact(self, size):
        result = bytearray()
        while len(result) < size:
            part = self.socket.recv(size - len(result))
            require(bool(part), "Connection ended without a complete frame")
            result.extend(part)
        return bytes(result)

    def receive_frame(self, remaining):
        first, second = self.read_exact(2)
        opcode = first & 15
        final = bool(first & 128)
        size = second & 127
        require(first & 112 == 0 and second & 128 == 0, "Unexpected frame flags from server")
        if opcode >= 8:
            require(final and size <= 125, "Invalid WebSocket control frame")
        if size == 126:
            (size,) = struct.unpack("!H", self.read_exact(2))
        elif size == 127:
            (size,) = struct.unpack("!Q", self.read_exact(8))
        if opcode < 8:
            require(size <= remaining, "Oversized response message")
        return opcode, final, self.read_exact(size)

    def heartbeat(self, opcode, payload):
        if opcode == 9:
            self.send_frame(10, payload)
        return opcode in (9, 10)

    def read_quiet_control(self, frame):
        # Consume only available bytes of this frame. Keep every other socket observable.
        size = 2 if len(frame) < 2 else 2 + frame[1]
        chunk = self.socket.recv(size - len(frame))
        require(chunk, "Connection ended during the quiet window")
        frame.extend(chunk)
        require(frame[0] in (0x89, 0x8A), "Unexpected server frame during the quiet window")
        if len(frame) >= 2:
            require(frame[1] <= 125, "Invalid WebSocket control frame")
            if len(frame) == 2 + frame[1]:
                self.heartbeat(frame[0] & 15, bytes(frame[2:]))
                frame.clear()

    def receive_json(self, *, reply_to_close=True):
        message = bytearray()
        expected = 1
        while True:
            opcode, final, payload = self.receive_frame(MAX_SERVER_MESSAGE - len(message))
            if self.heartbeat(opcode, payload):
                continue
            if opcode == 8:
                require(len(payload) != 1, "Invalid WebSocket close frame")
                code = struct.unpack("!H", payload[:2])[0] if len(payload) >= 2 else None
                payload[2:].decode("utf-8")
                if reply_to_close:
                    self.send_frame(8, payload)
                raise WebSocketClosed(code)
            require(opcode == expected, f"Unexpected server frame opcode {opcode}")
            message.extend(payload)
            if final:
                return json.loads(message.decode("utf-8"), object_pairs_hook=unique_object)
            expected = 0

    def subscribe(self, room):
        self.send_json({"type": "subscribe", "room": room})
        acknowledgment = self.receive_json()
        require(
            acknowledgment == {"type": "subscribed", "room": room},
            f"Incorrect subscription acknowledgment: {str(acknowledgment)[:256]}",
        )

    def close_normally(self):
        self.send_frame(8, struct.pack("!H", 1000))
        try:
            response = self.receive_json(reply_to_close=False)
        except WebSocketClosed as closed:
            require(closed.code in (None, 1000), f"Unexpected close reply {closed.code}")
        else:
            raise AssertionError(f"Expected a WebSocket close reply, got {response!r}")
        require(
            self.socket.recv(1) == b"", "Expected server to close TCP after WebSocket close reply"
        )

    def close(self):
        self.socket.close()


def quiet(seconds, *connections):
    peers = {peer.socket: peer for peer in connections}
    frames = {sock: bytearray() for sock in peers}
    deadline = time.monotonic() + seconds
    while peers:
        remaining = deadline - time.monotonic()
        watching = peers
        if remaining <= 0:
            # After the observation window only finish controls already in progress.
            watching = [sock for sock, frame in frames.items() if frame]
            if not watching:
                return
            remaining += CONTROL_COMPLETION_SECONDS
            require(remaining > 0, "Incomplete WebSocket control frame after quiet window")
        readable, _, _ = select.select(list(watching), [], [], remaining)
        for sock in readable:
            peers[sock].read_quiet_control(frames[sock])


def text_limits(port, mode):
    with closing(WireSocket(port)) as peer:
        room = "text-limit-" + os.urandom(8).hex()
        body = json.dumps({"type": "subscribe", "room": room}).encode("ascii")
        for size in (len(body), 32768, 32769):
            payload = body.ljust(size, b" ")
            if mode == "fragmented":
                midpoint = size // 2
                peer.send_frame(1, payload[:midpoint], final=False)
                quiet(0.1, peer)
                peer.send_frame(0, payload[midpoint:])
            else:
                peer.send_frame(1, payload)
            try:
                response = peer.receive_json()
            except WebSocketClosed as closed:
                require(
                    size == 32769 and closed.code == 1009,
                    f"Unexpected close {closed.code} at {size} bytes",
                )
            else:
                require(
                    size <= 32768 and response == {"type": "subscribed", "room": room},
                    f"Incorrect response to {mode} {size}-byte message",
                )
                print("subscribed unpadded" if size == len(body) else f"subscribed {size} bytes")
        print(f"Accepted {mode} text through 32768 bytes and closed at 32769 with 1009")


def multibyte_text_limit(port):
    body = '{"type":"subscribe","room":"é"}'.encode("utf-8")
    at_limit = body.ljust(32768, b" ")
    with closing(WireSocket(port)) as peer:
        peer.send_frame(1, at_limit)
        require(
            peer.receive_json() == {"type": "error", "code": "invalid_message"},
            "An in-limit message with a non-ASCII room must reject the field and stay open",
        )
        print("invalid_message at 32768 bytes")
        # One extra ASCII byte makes 32,769 UTF-8 bytes but only 32,768 characters.
        peer.send_frame(1, at_limit, final=False)
        peer.send_frame(0, b" ")
        try:
            response = peer.receive_json()
        except WebSocketClosed as closed:
            require(
                closed.code == 1009,
                f"Expected 1009 for oversized multibyte text, got {closed.code}",
            )
        else:
            raise AssertionError(f"Oversized multibyte text returned {response} instead of closing")


def pressure(port):
    with ExitStack() as sockets:
        slow = sockets.enter_context(closing(WireSocket(port, 4096)))
        healthy = sockets.enter_context(closing(WireSocket(port)))
        # At most 60 publishes per sender. No sender alone can fill a 64-message queue.
        publishers = [sockets.enter_context(closing(WireSocket(port))) for _ in range(10)]
        nonce = os.urandom(8).hex()
        room = "pressure-" + nonce
        slow.subscribe(room)
        healthy.subscribe(room)
        payload = nonce.ljust(16384, "x")
        deliveries = []
        deadline = time.monotonic() + 20

        # Read each acknowledgment and healthy delivery, leaving the small receive-window peer unread.
        for index in range(600):
            require(
                time.monotonic() < deadline, "Timed out inducing pressure on the stalled subscriber"
            )
            publisher = publishers[index % len(publishers)]
            event_id = f"{nonce}-{index}"
            publisher.send_json(
                {"type": "publish", "room": room, "id": event_id, "payload": payload}
            )
            ack = publisher.receive_json()
            count = ack.get("recipients")
            require(
                type(count) is int
                and count in (1, 2)
                and ack == {"type": "published", "id": event_id, "recipients": count},
                f"Incorrect pressure acknowledgment for {event_id}",
            )
            expected = {"type": "message", "room": room, "id": event_id, "payload": payload}
            require(
                healthy.receive_json() == expected, f"Incorrect healthy delivery for {event_id}"
            )
            deliveries.append(expected)
            if count == 1:
                break
        print(f"Healthy subscriber received all {len(deliveries)} acknowledged pressure messages")

        for index in range(len(deliveries) + 1):
            try:
                buffered = slow.receive_json()
            except WebSocketClosed as closed:
                require(closed.code == 1013, f"Expected slow close 1013, got {closed.code}")
                break
            except TimeoutError as timeout:
                raise AssertionError(
                    "Stalled subscriber stayed open under multi-publisher pressure"
                ) from timeout
            require(
                index < len(deliveries) and buffered == deliveries[index],
                "Incorrect stalled subscriber delivery",
            )
        else:
            raise AssertionError("Stalled subscriber stayed open under pressure")
        print(f"Slow subscriber received {index} buffered messages and then close 1013")

        deadline = time.monotonic() + 5
        for attempt in range(50):
            require(time.monotonic() < deadline, "Slow peer remained a member after its close")
            event_id = f"{nonce}-after-{attempt}"
            publisher.send_json(
                {"type": "publish", "room": room, "id": event_id, "payload": "still healthy"}
            )
            ack = publisher.receive_json()
            require(
                healthy.receive_json()
                == {"type": "message", "room": room, "id": event_id, "payload": "still healthy"},
                f"Incorrect post-close delivery for {event_id}",
            )
            count = ack.get("recipients")
            require(
                type(count) is int
                and count in (1, 2)
                and ack == {"type": "published", "id": event_id, "recipients": count},
                f"Incorrect post-close acknowledgment for {event_id}",
            )
            if count == 1:
                quiet(1, healthy, *publishers)
                print(
                    f"Healthy peer received all {len(deliveries)} pressure deliveries and the post-close probe"
                )
                return
            time.sleep(0.1)
        raise AssertionError("Slow peer remained a member after its close")


if __name__ == "__main__":
    mode, local_port, *arguments = sys.argv[1:]
    if mode == "subscribe":
        try:
            with closing(WireSocket(int(local_port))) as peer:
                peer.subscribe(arguments[0])
        except (OSError, ValueError, AssertionError, WebSocketClosed) as error:
            sys.exit(str(error))
    elif mode == "pressure":
        pressure(int(local_port))
    elif mode == "multibyte":
        multibyte_text_limit(int(local_port))
    else:
        text_limits(int(local_port), mode)
