"""Exercise the startup journal through the target session with an untimed HTTP fixture."""

import json
import sys
from types import SimpleNamespace

import pytest

from harness import lifecycle, target_session
from harness.events import event_receipt
from harness.target_session import LocalTargetSession

HTTP_FIXTURE = """
import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from harness.events import event_receipt

class Handler(BaseHTTPRequestHandler):
    def reply(self, body, media, *, declared=None, delay=None):
        self.send_response(200)
        self.send_header("Content-Type", media)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(declared if declared else len(body)))
        self.end_headers()
        if delay is None:
            self.wfile.write(body)
            return
        for byte in body:
            self.wfile.write(bytes([byte]))
            self.wfile.flush()
            time.sleep(delay)

    def do_GET(self):
        assert self.path == "/health"
        self.server.health = True
        self.reply(b"ok\\n", "text/plain; charset=utf-8", delay=0.6 if sys.argv[1] == "slow_health" else None)

    def do_POST(self):
        assert self.server.health and self.path == "/events"
        body = self.rfile.read(int(self.headers["Content-Length"]))
        receipt = event_receipt(json.loads(body)["events"])
        if sys.argv[1] == "wrong":
            receipt["idSum"] += 1
        self.reply(
            json.dumps(receipt).encode(), "application/json",
            declared=1000 if sys.argv[1] == "truncated" else None,
            delay=0.04 if sys.argv[1] == "slow" else None,
        )

HTTPServer(("127.0.0.1", int(os.environ["PORT"])), Handler).serve_forever()
"""


@pytest.mark.parametrize("response", ["correct", "wrong", "truncated", "slow_health", "slow"])
def test_startup_records_both_response_stages_and_does_not_yield_after_failure(
    tmp_path, monkeypatch, response
):
    repository = str(lifecycle.__file__.rsplit("/harness/", 1)[0])
    # Target launches with an isolated environment, so pass the source path explicitly.
    program = f"import sys; sys.path.insert(0, {repository!r})\n" + HTTP_FIXTURE
    runtime = SimpleNamespace(
        adapter=SimpleNamespace(language="python"),
        launch_command=lambda *args, **kwargs: [sys.executable, "-c", program, response],
    )
    adapter = SimpleNamespace(prepare=lambda workspace: runtime)
    observed = []

    monkeypatch.setattr(target_session, "source_hashes", lambda *args: None)
    monkeypatch.setattr(
        target_session, "conformance", lambda *args, **kwargs: observed.append("conformance")
    )
    monkeypatch.setattr(target_session, "complete_routes", lambda *_: observed.append("postflight"))
    monkeypatch.setattr(lifecycle, "check_process", lambda *_: None)
    if response in {"slow_health", "slow"}:
        monkeypatch.setattr(lifecycle, "STARTUP_TIMEOUT_NS", 1_000_000_000)
    session = LocalTargetSession(adapter, tmp_path, (), load_cpus=())

    if response == "correct":
        with session.running("upload", seed="1" * 32):
            observed.append("yield")
            session.target.restart()
        assert observed == ["conformance", "yield", "postflight"]
    else:
        expected = ValueError if response == "truncated" else AssertionError
        with pytest.raises(expected):
            with session.running("health", seed="1" * 32):
                pytest.fail("The target passed readiness with an incorrect response")
        assert observed == []

    assert session.target.process is None
    rows = [
        json.loads(row)
        for row in (session.target.context / "startup.ndjson").read_text().splitlines()
    ]
    assert len(rows) == (2 if response == "correct" else 1)
    for first in rows:
        assert first["schema"] == 2 and first["clock"] == "CLOCK_MONOTONIC"
        if response == "slow_health":
            assert first["health_ns"] is first["health_elapsed_ns"] is None
        else:
            assert first["launch_ns"] <= first["health_ns"]
            assert first["health_elapsed_ns"] == first["health_ns"] - first["launch_ns"]
        request = first["representative_request"]
        assert request["method"] == "POST" and request["path"] == "/events"
        assert request["expected_status"] == 200
        assert request["expected_json"] == event_receipt(
            json.loads(bytes.fromhex(request["body_hex"]))["events"]
        )
        if response == "correct":
            assert first["status"] == "ready"
            assert first["health_ns"] <= first["representative_ns"] == first["ready_ns"]
            assert first["representative_elapsed_ns"] == first["readiness_elapsed_ns"]
            assert first["failure"] is None
            resources = first["resources"]
            assert first["pid"] == resources["pid"]
            assert (
                first["ready_ns"]
                <= resources["sample_started_ns"]
                <= resources["sample_finished_ns"]
            )
            assert resources["cpu_seconds"] >= 0 and resources["peak_rss_kib"] > 0
            assert first["resource_scope"] == "adapter PID and its threads"
        else:
            assert first["status"] == "failed"
            assert first["failure"]["stage"] == (
                "health" if response == "slow_health" else "representative"
            )
            assert (first["health_ns"] or first["launch_ns"]) <= first["failure"]["observed_ns"]
            if response in {"slow_health", "slow"}:
                assert first["deadline_ns"] - first["launch_ns"] == 1_000_000_000
                assert first["failure"]["observed_ns"] - first["launch_ns"] < 2_000_000_000
                assert first["representative_response"] is None
            assert first["representative_ns"] is first["readiness_elapsed_ns"] is None
            assert first["resources"] is None

    if response == "correct":
        assert rows[0]["pid"] != rows[1]["pid"]
        assert [row["attempt"] for row in rows] == [1, 2]
        assert rows[0]["representative_request"] != rows[1]["representative_request"]
