"""Independent HTTP path control on the same route as the benchmark traffic."""

from contextlib import closing, contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from time import monotonic_ns
from urllib.parse import urlsplit

PAYLOADS = {"/reference/small": b"x" * 32, "/reference/bulk": b"x" * (64 * 1024)}


class ReferenceHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        payload = PAYLOADS.get(self.path)
        if payload is None:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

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


def sample_reference(endpoint):
    origin = urlsplit(endpoint)
    samples = {}
    with closing(HTTPConnection(origin.hostname, origin.port, timeout=5)) as connection:
        for path, expected in PAYLOADS.items():
            durations = []
            for _ in range(5):
                started = monotonic_ns()
                connection.request("GET", path)
                response = connection.getresponse()
                if response.status != 200 or response.read(len(expected) + 1) != expected:
                    raise ValueError(
                        "Reference endpoint returned unexpected benchmark control data"
                    )
                durations.append(monotonic_ns() - started)
            samples[path.rsplit("/", 1)[-1]] = durations
    return samples
