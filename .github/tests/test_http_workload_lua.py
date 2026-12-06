"""Replay the scenario's Lua hooks directly with deterministic HTTP responses."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from harness.corpus import CORPUS_FILE, read_rows, write_rows
from harness.http_window import FILE_BOUNDS

LUAJIT = os.environ.get("BENCHMARK_TEST_LUAJIT") or shutil.which("luajit")
WORKLOADS = Path(__file__).resolve().parents[2] / "harness/workloads"


@pytest.fixture
def replay(tmp_path):
    if not LUAJIT:
        pytest.skip("Set BENCHMARK_TEST_LUAJIT to a LuaJIT executable for direct hook replay")

    def run(scenario, script, *fixtures):
        arguments = [
            "closed-window-v2",
            WORKLOADS / "closed_window.lua",
            tmp_path,
            3,
            2,
            ",".join(map(str, FILE_BOUNDS)),
            *fixtures,
        ]
        args = ", ".join(json.dumps(str(value)) for value in arguments)
        fixture = tmp_path / "replay.lua"
        fixture.write_text(
            f"""
wrk = {{format = function(method, path, headers, body) return body or path end}}
dofile({json.dumps(str(WORKLOADS / (scenario + ".lua")))})
setup({{set = function(_, key, value) _G[key] = value end}})
init({{{args}}})
local json = {{["CONTENT-TYPE"]="application/json; charset=utf-8", ["Cache-Control"]="no-store"}}
{script}
window_done()
""",
            encoding="utf-8",
        )
        subprocess.run([LUAJIT, fixture], check=True, timeout=5)
        columns = read_rows(tmp_path / "worker-1.window.tsv")
        return {phase: values[:3] for phase, band, *values in columns if band == "0"}

    return run


def test_health_checks_protected_headers_and_http_framing(replay):
    evidence = replay(
        "health",
        r"""
local headers = {["Content-Type"]="text/plain;charset=utf-8", ["Cache-Control"]="no-store"}
response(200, headers, "ok\n", 0, 0, "measured", 12340, false)
headers["Transfer-Encoding"] = "chunked"
response(200, headers, "ok\n", 2, 0, "measured", 12340, false)
headers["Content-Length"] = "3"
response(200, headers, "ok\n", 0, 1, "drain", 12340, false)
headers["Content-Length"] = nil
response(200, headers, "ok\n", 2, 1, "drain", 12340, true)
""",
    )
    assert evidence == {"measured": ["2", "0", "0"], "drain": ["0", "2", "0"]}


def test_json_uses_connection_lanes_and_legal_json_whitespace(tmp_path, replay):
    rows = [
        (
            '{"fixture":1}',
            '{"accepted":8,"clicks":2,"durationMsTotal":10,"idSum":1,"noteBytes":16}',
        ),
        (
            '{"fixture":2}',
            '{"accepted":8,"clicks":2,"durationMsTotal":10,"idSum":2,"noteBytes":16}',
        ),
        (
            '{"fixture":3}',
            '{"accepted":8,"clicks":0,"durationMsTotal":11,"idSum":3,"noteBytes":18}',
        ),
    ]
    write_rows(tmp_path / "1.tsv", rows)
    evidence = replay(
        "json",
        r"""
assert(request(0, 0) == '{"fixture":1}')
assert(request(2, 0) == '{"fixture":2}')
assert(request(0, 1) == '{"fixture":3}')
assert(request(2, 1) == nil)
local reply = [[{"id\u0053um":3,"noteBytes":18,"durationMsTotal":11,"clicks":-0,"accepted":8}]]
response(200, json, reply, 0, 1, "measured", 20000, false)
local wrong = '{"accepted":8,\v"clicks":2,"durationMsTotal":10,"idSum":2,"noteBytes":16}'
response(200, json, wrong, 2, 0, "drain", 20000, false)
""",
        tmp_path,
        "sharded",
    )
    assert evidence == {"measured": ["1", "0", "0"], "drain": ["0", "1", "0"]}

    counters = {row[0]: row[-1] for row in read_rows(tmp_path / "worker-1.window.tsv")}
    assert counters == {"measured": str(len(rows[2][0])), "drain": "0"}


def test_download_compares_the_bytes_and_required_length(tmp_path, replay):
    files = tmp_path / "files"
    files.mkdir()
    for name in ("one", "two", "nil"):
        (files / f"{name}.bin").write_bytes(name.encode())
    write_rows(
        tmp_path / CORPUS_FILE, [(f"{name}.bin", 3, "unused") for name in ("one", "two", "nil")]
    )
    evidence = replay(
        "download",
        """
assert(request(0, 0) == "/files/one.bin")
assert(request(0, 1) == "/files/two.bin")
assert(request(0, 2) == "/files/one.bin")
local headers = {["Content-Type"]="application/octet-stream", ["Cache-Control"]="no-store", ["Content-Length"]="3"}
response(200, headers, "one", 0, 0, "measured", 12000, false)
headers["Content-Length"] = "2"
response(200, headers, "two", 0, 1, "drain", 15000, false)
""",
        tmp_path / CORPUS_FILE,
        tmp_path,
        "sharded",
    )
    assert evidence == {"measured": ["1", "0", "0"], "drain": ["0", "1", "0"]}


def test_catalog_retains_late_receipt_identity(tmp_path, replay):
    requests = tmp_path / "requests.txt"
    write_rows(requests, [("/one",), ("/two",)])
    evidence = replay(
        "catalog",
        """
assert(request(0, 0) == "/one")
assert(request(0, 1) == "/two")
response(200, json, '{"page":2}', 0, 1, "drain", 12000, false)
""",
        requests,
        tmp_path,
        "sharded",
    )
    assert evidence == {"measured": ["0", "0", "0"], "drain": ["0", "0", "1"]}
    assert (tmp_path / "worker-1.receipts").read_bytes() == b'0\t1\tdrain\t12000\t{"page":2}\0'


def test_upload_receipt_keeps_sequence_after_missing_response(tmp_path, replay):
    directory = tmp_path / "1"
    directory.mkdir()
    for name in ("first", "other", "third"):
        (directory / name).write_bytes(name.encode())
    write_rows(
        directory / CORPUS_FILE,
        [(name, "multipart/form-data", name, 5, "digest") for name in ("first", "other", "third")],
    )
    evidence = replay(
        "upload",
        """
assert(request(0, 0) == "first")
assert(request(2, 0) == "other")
assert(request(0, 1) == "third")
assert(request(2, 1) == nil)
window_failure(0, 0, "measured", "read_errors")
response(201, json, '{"id":"third","bytes":5,"sha256":"digest"}', 0, 1, "measured", 12000, false)
""",
        tmp_path,
        tmp_path,
        "sharded",
    )
    assert evidence == {"measured": ["0", "0", "1"], "drain": ["0", "0", "0"]}
    assert "read_errors=1" in [fields[-2] for fields in read_rows(tmp_path / "worker-1.window.tsv")]
    assert (tmp_path / "worker-1.receipts").read_bytes() == (
        b'0\t1\tmeasured\t12000\t{"id":"third","bytes":5,"sha256":"digest"}\0'
    )


def test_seeded_json_wraps_templates_with_distinct_typed_values(tmp_path, replay):
    from harness.events import event_receipt
    from harness.http_templates import RECIPE, json_templates

    seed = "a61b" * 8
    directory = tmp_path / "events"
    json_templates(directory, seed)
    fixtures = (directory / CORPUS_FILE, RECIPE, seed)
    admissions = ((0, 0), (0, 128), (2, 0), (0, 4294967295))
    statements = []
    for index, (connection, sequence) in enumerate(admissions):
        path = json.dumps(str(tmp_path / f"request-{index}"))
        statements.append(
            f'local f = assert(io.open({path}, "wb")); f:write(request({connection}, {sequence})); f:close()'
        )
    replay("json", "\n".join(statements), *fixtures)
    bodies = [(tmp_path / f"request-{index}").read_bytes() for index in range(len(admissions))]
    assert len(set(bodies)) == len(bodies)
    assert len(bodies[0]) == len(bodies[1])
    replies = []
    for body, (connection, sequence) in zip(bodies, admissions):
        events = json.loads(body)["events"]
        assert len({event["id"] for event in events}) == 8
        assert all(
            1 <= event["id"] <= 2147483647 and 0 <= event["durationMs"] <= 60000 for event in events
        )
        answer = json.dumps(json.dumps(event_receipt(events)))
        replies.append(
            f'response(200, json, {answer}, {connection}, {sequence}, "measured", 12340, false)'
        )
    # A previous answer for the very same template must fail at the next cycle.
    stale = replies[0].replace(', 0, 0, "measured"', ', 0, 128, "drain"')
    evidence = replay("json", "\n".join([*replies, stale]), *fixtures)
    assert evidence == {"measured": ["4", "0", "0"], "drain": ["0", "1", "0"]}


def test_seeded_upload_digest_matches_the_transmitted_file_after_wrap(tmp_path, replay):
    import hashlib
    from email.parser import BytesParser
    from email.policy import default

    from harness.http_templates import RECIPE, TEMPLATES, expected_upload, write_upload_templates
    from harness.http_window import cyclic_slot

    seed = "a61b" * 8
    directory = tmp_path / "uploads"
    write_upload_templates(directory, seed)
    manifest = directory / CORPUS_FILE
    rows = read_rows(manifest)
    admissions = ((0, 0), (0, TEMPLATES), (2, 0), (0, 4294967295))
    script = []
    for index, (connection, sequence) in enumerate(admissions):
        path = json.dumps(str(tmp_path / f"request-{index}"))
        script.append(
            f'local f = assert(io.open({path}, "wb")); f:write(request({connection}, {sequence})); f:close()'
        )
    replay("upload", "\n".join(script), manifest, tmp_path, RECIPE)
    identities, digests = set(), set()
    for index, (connection, sequence) in enumerate(admissions):
        media = rows[cyclic_slot(connection, sequence, TEMPLATES)][1]
        request = (tmp_path / f"request-{index}").read_bytes()
        message = BytesParser(policy=default).parsebytes(
            b"Content-Type: " + media.encode() + b"\r\n\r\n" + request
        )
        fields = {
            p.get_param("name", header="content-disposition"): p.get_payload(decode=True)
            for p in message.iter_parts()
        }
        document = fields["documentId"].decode()
        assert fields["file"].startswith(f"{connection:04x}{sequence:08x}".encode())
        digest = hashlib.sha256(fields["file"]).hexdigest()
        expected = expected_upload(seed, connection, sequence)
        actual = (document, len(fields["file"]), digest, len(request))
        assert actual == expected
        identities.add(document)
        digests.add(digest)
    assert len(identities) == len(digests) == len(admissions)
