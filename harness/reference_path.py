"""Independent HTTP path control on the same route as the benchmark traffic."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from hashlib import shake_128
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from time import monotonic_ns
from urllib.parse import urlsplit

from harness.window_quality import TRANSFER_BLOCK_BYTES, TRANSFER_SECONDS, TRANSFER_STREAMS

PAYLOADS = {"/reference/small": b"x" * 32, "/reference/bulk": b"x" * (64 * 1024)}


TRANSFER_PATH = "/reference/transfer"
TRANSFER_BODY = shake_128(b"benchmark path control v1").digest(TRANSFER_BLOCK_BYTES)


class ReferenceHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    # Flush the small response head and body together at the end of the request.
    wbufsize = 8192

    def do_GET(self):
        payload = TRANSFER_BODY if self.path == TRANSFER_PATH else PAYLOADS.get(self.path)
        if payload is None:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self):
        if self.path != TRANSFER_PATH or self.headers.get("Content-Length") != str(
            len(TRANSFER_BODY)
        ):
            self.send_error(400)
            return
        if self.rfile.read(len(TRANSFER_BODY)) != TRANSFER_BODY:
            self.send_error(400)
            return
        self.send_response(204)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def log_message(self, _format, *_args):
        # The control protocol uses stdout. Suppress the reference HTTP access log.
        pass


@contextmanager
def reference_server(port):
    with ThreadingHTTPServer(("127.0.0.1", port), ReferenceHandler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1})
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()


def transfer_sample(origin, direction, seconds):
    def exchange(connection):
        if direction == "download":
            connection.request("GET", TRANSFER_PATH)
            reply = connection.getresponse()
            valid = reply.status == 200 and reply.read(len(TRANSFER_BODY) + 1) == TRANSFER_BODY
        else:
            connection.request("POST", TRANSFER_PATH, body=TRANSFER_BODY)
            reply = connection.getresponse()
            valid = reply.status == 204 and reply.read(1) == b""
        if not valid:
            raise ValueError(f"Unverified {direction} path control")

    with ExitStack() as stack, ThreadPoolExecutor(max_workers=TRANSFER_STREAMS) as pool:
        connections = [
            stack.enter_context(closing(HTTPConnection(origin.hostname, origin.port, timeout=10)))
            for _ in range(TRANSFER_STREAMS)
        ]
        warmup = monotonic_ns()
        list(pool.map(exchange, connections))
        started = monotonic_ns()
        cutoff = started + seconds * 1e9

        def stream(connection):
            count = 0
            while monotonic_ns() < cutoff:
                exchange(connection)
                count += len(TRANSFER_BODY)
            return count

        verified = sum(pool.map(stream, connections))
        ended = monotonic_ns()
        return {
            "streams": TRANSFER_STREAMS,
            "verified_bytes": verified,
            "warmup_start_ns": warmup,
            "start_ns": started,
            "end_ns": ended,
            "elapsed_ns": ended - started,
        }


def sample_reference(endpoint, *, transfer_seconds=TRANSFER_SECONDS):
    origin = urlsplit(endpoint)
    samples = {"payload_stages": {}}
    with closing(HTTPConnection(origin.hostname, origin.port, timeout=5)) as connection:
        for path, expected in PAYLOADS.items():
            durations = []
            begin = monotonic_ns()
            for _ in range(6):
                started = monotonic_ns()
                connection.request("GET", path)
                response = connection.getresponse()
                if response.status != 200 or response.read(len(expected) + 1) != expected:
                    raise ValueError(
                        "Reference endpoint returned unexpected benchmark control data"
                    )
                durations.append(monotonic_ns() - started)
            name = path.rsplit("/", 1)[-1]
            samples[name] = durations[1:]
            samples["payload_stages"][name] = {
                "start_ns": begin,
                "end_ns": monotonic_ns(),
                "warmup_ns": durations[0],
            }
    samples["transfer"] = {
        direction: transfer_sample(origin, direction, transfer_seconds)
        for direction in ("upload", "download")
    }
    return samples


def cpu_reference():
    """Five warmed wall-clock observations of the same JSON and memory-copy work."""
    records = [{"id": n, "labels": ["benchmark", str(n)], "value": n * 17} for n in range(4096)]
    source = bytearray(b"z") * (4 * 1024**2)
    destination = bytearray(len(source))
    durations = []
    begin = monotonic_ns()
    for _ in range(6):
        started = monotonic_ns()
        decoded = json.loads(json.dumps(records, separators=(",", ":")))
        destination[:] = source
        durations.append(monotonic_ns() - started)
        if decoded != records or destination != source:
            raise ValueError("Invalid local compute reference")
    return durations[1:], {"start_ns": begin, "end_ns": monotonic_ns(), "warmup_ns": durations[0]}


def target_cpu_reference():
    affinity = os.sched_getaffinity(0)
    try:
        samples, stages = {}, {}
        for cpu in sorted(affinity):
            os.sched_setaffinity(0, {cpu})
            samples[str(cpu)], stages[str(cpu)] = cpu_reference()
        return samples, stages
    finally:
        os.sched_setaffinity(0, affinity)
