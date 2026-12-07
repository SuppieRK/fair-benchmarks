"""Check the replay format and the failure cases the driver must reject."""

import hashlib
import json
import subprocess
import sys

import pytest

from harness.automation import changed_paths
from harness.corpus import (
    CORPUS_FILE,
    catalog_corpus,
    catalog_fixture,
    event_corpus,
    file_corpus,
    fixed_seed,
    payload_sizes,
    read_rows,
    webhook_corpus,
    websocket_corpus,
)
from harness.events import event_receipt
from harness.http import assert_json
from harness.runtime import java_inventory, write_json
from harness.trace import bytes_read, expect_file_reads, trace_position

SEED = "0123456789abcdef0123456789abcdef"


@pytest.mark.parametrize(
    ("environment", "expected"),
    [
        ('sys.platform = "win32"', "Use Linux or WSL2"),
        ('platform.python_version = lambda: "3.12.3"', "Use CPython"),
    ],
)
def test_cli_validates_environment_before_importing_verifier(environment, expected):
    bootstrap = f"""
import platform
import runpy
import sys
import harness.runtime
{environment}
sys.modules["harness.verify"] = None
runpy.run_module("harness", run_name="__main__")
"""
    result = subprocess.run(
        [sys.executable, "-c", bootstrap, "verify", "--all", "--adapter", "javalin"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert result.stderr.startswith(expected)


def test_seeded_event_sizes_and_expected_receipts(tmp_path):
    path = tmp_path / CORPUS_FILE
    event_corpus(path, SEED, 32, 16, 32)
    rows = read_rows(path)
    measured = [(len(body.encode("utf-8")),) for body, _ in rows]
    sizes = payload_sizes(measured, 16, 17, 5490)
    assert sizes["wire_bytes"]["total"] == 17 * 5490
    assert sizes["distinct_sizes"] == 17
    for sent, expected in rows:
        assert json.loads(expected) == event_receipt(json.loads(sent)["events"])
    assert fixed_seed("json", "16") == "0" * 30 + "10"
    assert fixed_seed("download", SEED) == SEED
    assert len(fixed_seed("catalog")) == 32
    with pytest.raises(ValueError, match="32 lowercase"):
        fixed_seed("upload", "16")


def test_file_fixtures_keep_size_distribution_and_content(tmp_path):
    served = tmp_path / "served"
    served.mkdir()
    downloads = tmp_path / "downloads"
    uploads = tmp_path / "uploads"
    file_corpus(downloads, SEED, 16, 8, 8, served=served)
    file_corpus(uploads, SEED, 16, 8, 8)
    sizes = payload_sizes(read_rows(downloads / "payload-sizes.tsv"), 8, 9, 87552)
    assert sizes["wire_bytes"]["mean"] == 87552
    sizes = payload_sizes(read_rows(uploads / "payload-sizes.tsv"), 8, 9, 87895, 87552)
    assert sizes["file_bytes"]["total"] == 9 * 87552
    for name, length, digest in read_rows(downloads / CORPUS_FILE):
        actual = (served / name).read_bytes()
        assert len(actual) == int(length)
        assert hashlib.sha256(actual).hexdigest() == digest


def test_catalog_fixtures_have_fixed_counts_and_valid_page_windows(tmp_path):
    records = catalog_fixture(SEED)
    assert len(records) == 16389
    catalog_corpus(tmp_path, SEED, records)
    for name, count in (("warmup", 256), ("measurement", 1024)):
        rows = read_rows(tmp_path / name / CORPUS_FILE)
        assert len(rows) == count
        for query, answer, kind in rows:
            assert query.startswith("/catalog?")
            page = json.loads(answer)
            ids = [row["id"] for row in page["items"]]
            assert ids == sorted(ids)
            if kind in {"absent", "past_end"}:
                assert not ids


def test_signed_mix_and_room_distribution(tmp_path):
    hooks, sockets = tmp_path / "hooks", tmp_path / "sockets"
    sockets.mkdir()
    key = b"private-test-key"
    webhook_corpus(hooks, SEED, 40, 0, key)
    rows = read_rows(hooks / CORPUS_FILE)
    assert sum(row[1] == "403" for row in rows) == 8
    for id_, status, signature, result in rows:
        body = (hooks / "requests" / f"{id_}.json").read_bytes()
        assert json.loads(body)["eventId"] == id_
        assert json.loads(result) == (
            {"accepted": True, "eventId": id_}
            if status == "200"
            else {"error": "invalid_signature"}
        )
        assert len(signature) == 71
    websocket_corpus(sockets, SEED, 20)
    rows = read_rows(sockets / CORPUS_FILE)
    assert len({row[1] for row in rows}) == 200
    assert len([row for row in rows if row[0] == "measured"]) == 160
    alpha, beta, empty = read_rows(sockets / "rooms.tsv")[0]
    assert [sum(row[2] == name for row in rows) for name in (alpha, beta, empty)] == [125, 50, 25]


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"groupId": "com.google.code.gson"}, "Forbidden runtime dependency"),
        ({"groupId": "unlisted"}, "Unexpected runtime dependency"),
        ({"classifier": "custom"}, "Unapproved runtime artifact"),
        ({"version": "2"}, "Unapproved runtime dependency version"),
    ],
)
def test_java_policy_rejects_artifact_changes(tmp_path, changes, message):
    node = {
        "groupId": "approved.group",
        "artifactId": "library",
        "type": "jar",
        "version": "1",
        "scope": "runtime",
    }
    jar = tmp_path / "approved/group/library/1/library-1.jar"
    jar.parent.mkdir(parents=True)
    jar.write_bytes(b"known artifact")
    classpath = tmp_path / "classpath"
    classpath.write_text(str(jar))
    graph = tmp_path / "graph.json"
    write_json(graph, {"children": [node]})
    policy = {"approved.group:library": "1"}
    digest = hashlib.sha256(jar.read_bytes()).hexdigest()
    pins = {"approved.group:library:1": digest}
    assert digest in java_inventory(classpath, graph, policy, pins)
    jar.write_bytes(b"modified artifact")
    with pytest.raises(ValueError, match="SHA-256 differs"):
        java_inventory(classpath, graph, policy, pins)
    jar.write_bytes(b"known artifact")
    write_json(graph, {"children": [{**node, **changes}]})
    with pytest.raises(ValueError, match=message):
        java_inventory(classpath, graph, policy, pins)


def test_trace_can_follow_split_reads_across_a_clock_jump(tmp_path):
    file = tmp_path / "probe.bin"
    log = tmp_path / "file-access.strace"
    log.write_text(f'20 100.15 read(1<{file}>, "", 5) = 5\n')
    first = trace_position(tmp_path)
    with log.open("a") as out:
        out.write(f"21 99.02 sendfile(2, 1<{file}>, NULL, 7 <unfinished ...>\n")
        out.write("21 99.03 <... sendfile resumed>) = 7\n")
    expect_file_reads(tmp_path, file, first, 7)
    assert bytes_read(log.read_text().splitlines()[first:], file) == 7
    assert bytes_read(log.read_text().splitlines()[first:], tmp_path / "other.bin") == 0


def test_duplicate_escaped_property_is_rejected():
    with pytest.raises(AssertionError, match="Duplicate JSON property"):
        assert_json(rb'{"id":1,"\u0069d":1}', {"id": 1})


def test_git_diff_selects_changes_against_the_first_parent(tmp_path):
    git = ["git", "-C", tmp_path]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "config", "user.name", "Benchmark fixture"], check=True)
    subprocess.run([*git, "config", "user.email", "fixture@example.test"], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "base"], check=True)
    (tmp_path / "README.md").touch()
    subprocess.run([*git, "add", "README.md"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "head"], check=True)
    assert changed_paths(tmp_path) == ["README.md"]


def test_download_audit_reports_denied_tracing_before_launch(tmp_path, monkeypatch):
    from harness.trace import download_trace

    tracer = tmp_path / "strace"
    tracer.write_text("#!/bin/sh\necho 'ptrace: Operation not permitted' >&2\nexit 1\n")
    tracer.chmod(0o755)
    monkeypatch.setenv("PILOT_DOWNLOAD_TRACE", str(tracer))
    with pytest.raises(ValueError, match="download audit.*ptrace: Operation not permitted"):
        download_trace(tmp_path, [], required=True)
