"""Reconcile deterministic HTTP exchanges without running a timed workload."""

import hashlib
import json
import os
from types import SimpleNamespace

import pytest

from harness import peak
from harness.corpus import CORPUS_FILE, write_rows
from harness.evidence_audit import audit_evidence, secret_markers
from harness.http_templates import RECIPE, expected_upload
from harness.http_window import GOODPUT_UNITS, TERMINALS, file_band, reconcile_http_window
from harness.peak_http import HttpFixtures, offered_json
from harness.receipt_replay import replay_http
from harness.runtime import write_json
from harness.target_session import LocalTargetSession


def transport(seconds, issued, measured, *, drain=0, read_errors=0, complete=True, body_bytes=None):
    start = 1_000_000_000
    cutoff = start + seconds * 1_000_000_000
    phases = {name: dict.fromkeys(TERMINALS, 0) for name in ("measured", "drain")}
    phases["measured"].update(responses=measured, read_errors=read_errors)
    phases["drain"]["responses"] = drain
    outstanding = sum(issued) - measured - read_errors
    measured_bytes, drain_bytes = body_bytes or (3 * measured, 3 * drain)
    return {
        "config": {"launched": len(issued)},
        "errors": {"connect": 0},
        "workload": {"thread_share": 0.1},
        "closed_window": {
            "schema": 3,
            "admitted_request_bytes": 220 * sum(issued),
            "measured_response_bytes": 149 * measured + measured_bytes,
            "drain_response_bytes": 149 * drain + drain_bytes,
            "start_ns": start,
            "cutoff_ns": cutoff,
            "drain_end_ns": cutoff + 1_000_000_000,
            "drain_complete": complete,
            "cpu_start": {"monotonic_ns": start, "process_ns": 10},
            "cpu_cutoff": {"monotonic_ns": cutoff, "process_ns": 10 + seconds * 100_000_000},
            "measured_max_lua_worker_ns": seconds * 100_000_000,
            "measured_response_body_bytes": measured_bytes,
            "drain_response_body_bytes": drain_bytes,
            "issued": sum(issued),
            "issued_by_connection": issued,
            "outstanding_at_cutoff": outstanding,
            "unresolved_after_drain": outstanding - drain,
            "cancellations": 0,
            "after_drain": 0,
            "watchdog_unavailable": 0,
            "input_exhausted_connections": 0,
            **phases,
        },
    }


def generator_observation():
    return {
        "exit_code": 0,
        "generator_busy": 0.1,
        "target_before": {
            "allocated_cpus": [0],
            "host_cpu_ticks": {"cpu0": [0] * 8},
            "cpu_seconds": 1,
            "monotonic_ns": 1_000_000_000,
        },
        "target_after": {
            "allocated_cpus": [0],
            "host_cpu_ticks": {"cpu0": [100] + [0] * 7},
            "cpu_seconds": 2,
            "cpu_capacity": 1,
            "monotonic_ns": 4_000_000_000,
        },
    }


def warmed_transport(report):
    window = report["closed_window"]
    for bound in ("start_ns", "cutoff_ns", "drain_end_ns"):
        window[bound] += 10_000_000_000
    for bound in ("cpu_start", "cpu_cutoff"):
        window[bound]["monotonic_ns"] += 10_000_000_000
    connections = report["config"]["launched"]
    window["schema"] = 5
    window["traffic_warmup"] = {
        "start_ns": window["start_ns"] - 10_000_000_000,
        "active": [True] * connections,
        "admissions": connections,
        "responses": connections,
        "connect_failures": 0,
        "carry_in_request_bytes": 0,
        "carry_in_response_bytes": 0,
    }
    window["occupancy_by_connection"] = [
        {
            "idle_ns": window["cutoff_ns"] - window["start_ns"] - 1_000_000,
            "longest_gap_ns": window["cutoff_ns"] - window["start_ns"] - 1_000_000,
            "through_cutoff": True,
        }
        for _ in range(connections)
    ]
    return report


@pytest.mark.parametrize("missing", (None, "closed_window", "worker", "warmup"))
def test_http_driver_passes_the_fixed_profile_to_zrk(tmp_path, monkeypatch, missing):
    calls = []
    endpoint = "http://target.example:8080"

    def run(_session, command, log, _timeout, cpus):
        assert {"--closed", "--closed-window", "-c6", "-t2", "closed-window-v2"} <= set(command)
        assert command[command.index("--warmup") + 1] == "10s"
        assert not any(str(argument).startswith("-R") for argument in command)
        assert cpus == (1, 2)
        duration = next(argument for argument in command if str(argument).startswith("-d"))
        calls.append(duration)
        report = warmed_transport(transport(int(duration[2:-1]), [1] * 6, 6))
        assert f"{endpoint}/health" in command
        report["target"] = {"url": f"{endpoint}/health", "method": "GET"}
        if missing == "closed_window":
            del report["closed_window"]
        if missing == "warmup":
            del report["closed_window"]["traffic_warmup"]
        write_json(log.parent / peak.ZRK_REPORT, report)
        for worker in range(1, 2 if missing == "worker" else 3):
            write_rows(
                log.parent / f"worker-{worker}.window.tsv",
                [("measured", 0, 3, 0, 0, 9, 9, "100=3", ""), ("drain", 0, 0, 0, 0, 0, 0, "", "")],
            )
        return generator_observation()

    monkeypatch.setattr(peak, "resource_limits", lambda cpus: {"cpu_capacity": len(cpus)})
    monkeypatch.setattr(peak, "check_cpu_cores", lambda _: None)
    monkeypatch.setattr(peak, "checked_zrk", lambda _: ("zrk", {"zrk": "zrk 3.0.5"}))
    monkeypatch.setattr(peak, "run_generator", run)
    config = SimpleNamespace(scenario="health", load_cpus=(1, 2), concurrency=6, fixture_rate=None)
    driver = peak.ZrkWindows(config, tmp_path)
    for phase, seconds in (("warmup", 3), ("measurement-1", 4)):
        path = tmp_path / "evidence" / phase
        prepared = peak.prepare_window(driver, endpoint, path, seconds)
        result = peak.record_window(driver, None, prepared)
        assert json.loads((path / "window.json").read_bytes())["verdict"] == result["verdict"]
        if missing:
            assert result["verdict"] == "execution_failed"
            assert result["goodput"] is None
        else:
            assert result["verdict"] == "insufficient_client_load"
            assert result["http_message_bytes"] == {"upload": 6 * 220, "download": 6 * 152}
            assert result["goodput"] == 6 / seconds
            assert result["p95_ms"] == 1
    assert calls == ["-d3s", "-d4s"]
    assert (tmp_path / "evidence/generator-build.json").is_file()
    peak.bundle(tmp_path, tmp_path / "evidence")
    audit_evidence(
        tmp_path,
        secret_markers(
            {
                "BENCHMARK_ENDPOINT": endpoint,
                "BENCHMARK_SSH_DESTINATION": "bench@target.example",
                "BENCHMARK_SSH_PRIVATE_KEY": "synthetic-private-key",
            }
        ),
    )
    assert json.loads((path / peak.ZRK_REPORT).read_bytes())["target"] == {
        "url": "${BENCHMARK_HTTP_ORIGIN}/health",
        "method": "GET",
    }


@pytest.mark.parametrize("short_counter", (False, True))
def test_upload_matches_the_right_fixture_after_a_read_error(tmp_path, monkeypatch, short_counter):
    def run(_session, _command, log, _timeout, _cpus):
        path = log.parent
        seed = json.loads((path / "corpus-replay.json").read_text())["seed"]
        _, first_size, _, first_body_size = expected_upload(seed, 0, 0)
        name, size, digest, body_size = expected_upload(seed, 0, 1)
        payload = json.dumps({"id": name, "bytes": int(size), "sha256": digest}).encode()
        write_rows(
            path / "worker-1.window.tsv",
            [
                ("measured", 0, 0, 0, 1, 0, 0, "", ""),
                (
                    "measured",
                    file_band(first_size),
                    0,
                    0,
                    0,
                    0,
                    0,
                    "",
                    "read_errors=1",
                ),
                ("drain", 0, 0, 0, 0, 0, 0, "", ""),
            ],
        )
        (path / "worker-1.receipts").write_bytes(b"0\t1\tmeasured\t12000\t" + payload + b"\0")
        report = transport(4, [2], 1, read_errors=1, body_bytes=(len(payload), 0))
        report["closed_window"]["admitted_request_bytes"] += first_body_size + body_size
        if short_counter:
            report["closed_window"]["admitted_request_bytes"] = 142
        write_json(path / peak.ZRK_REPORT, warmed_transport(report))
        expected.append((name, int(size), digest))
        verified_body_bytes.update(upload=int(body_size), download=len(payload))
        return generator_observation()

    def verify_uploads(promised):
        assert promised == expected
        return {}

    expected = []
    verified_body_bytes = {}
    monkeypatch.setattr(peak, "resource_limits", lambda cpus: {"cpu_capacity": len(cpus)})
    monkeypatch.setattr(peak, "check_cpu_cores", lambda _: None)
    monkeypatch.setattr(peak, "checked_zrk", lambda _: ("zrk", {"zrk": "zrk 3.0.5"}))
    monkeypatch.setattr(peak, "run_generator", run)
    config = SimpleNamespace(scenario="upload", load_cpus=(1,), concurrency=1, fixture_rate=1)
    driver = peak.ZrkWindows(config, tmp_path)
    path = tmp_path / "measurement-1"
    prepared = peak.prepare_window(driver, "http://target.example:8080", path, 4)
    scratch = tmp_path / "upload-input" / path.name
    assert list(scratch.rglob("*.multipart"))

    result = peak.record_window(driver, SimpleNamespace(verify_uploads=verify_uploads), prepared)

    if short_counter:
        assert result["verdict"] == "execution_failed"
        assert "admitted HTTP request bytes" in result["failure"]["message"]
        return
    assert (result["issued"], result["correct"], result["correct_completion_share"]) == (2, 1, 0.5)
    assert (result["goodput_count"], result["goodput"], result["goodput_unit"]) == (
        1,
        0.25,
        "verified_files/s",
    )
    assert result["errors"]["read_errors"] == 1
    assert (
        sum(
            group["read_errors"]
            for group in result["groups"]["measured"]["by_file_size_band"].values()
        )
        == 1
    )
    assert all(
        group["outstanding_at_cutoff"] == 0
        for group in result["file_admissions_by_size_band"].values()
    )
    assert result["verified_bytes"] == expected[0][1]
    assert result["http_message_bytes"] == {
        "upload": result["input"]["request_body_bytes"] + 2 * 220,
        "download": verified_body_bytes["download"] + 149,
    }
    assert result["verified_body_bytes"] == verified_body_bytes
    assert sum(group["issued"] for group in result["input"]["by_file_size_band"].values()) == 2
    assert not scratch.exists()
    assert (path / "files-on-disk.tsv").is_file()
    replay_profile = {
        "scenario": "upload",
        "fixture_recipe": RECIPE,
        "seed": driver.seed,
        "concurrency": 1,
        "load_cpus": [1],
    }
    documents = {
        name: (path / name).read_bytes() for name in (peak.ZRK_REPORT, "worker-1.window.tsv")
    }
    arm = json.loads((path / "window.json").read_bytes())
    assert replay_http(path, path.name, replay_profile, arm, documents, "")
    replay_profile["seed"] = "ee" * 16
    with pytest.raises(AssertionError):
        replay_http(path, path.name, replay_profile, arm, documents, "")


@pytest.mark.parametrize("scenario", ("health", "json", "download"))
def test_immediate_verification_separates_cutoff_from_drain(tmp_path, scenario):
    size = {
        "health": 3,
        "json": len(
            b'{"accepted":8,"clicks":2,"durationMsTotal":15000,"idSum":2400000000,"noteBytes":35}'
        ),
        "download": 10,
    }[scenario]
    rows = [("measured", 0, 1, 0, 0, size, size, "200=1", ""), ("drain", 0, 0, 1, 0, 20, 0, "", "")]
    if scenario == "download":
        rows += [
            ("measured", 1, 1, 0, 0, 10, 10, "200=1", ""),
            ("drain", 2, 0, 1, 0, 20, 0, "", ""),
        ]
    write_rows(tmp_path / "worker-1.window.tsv", rows)
    report = transport(3, [2, 1], 1, drain=1, body_bytes=(size, 20))
    result = reconcile_http_window(tmp_path, report, 3, scenario, 2, 1)
    assert result["goodput_unit"] == GOODPUT_UNITS[scenario]
    assert (result["outstanding_at_cutoff"], result["unresolved_after_drain"]) == (2, 1)
    assert (result["correct"], result["wrong"], result["p95_ms"]) == (1, 1, 2)
    assert result["groups"]["drain"]["response_body_bytes"] == 20
    if scenario == "download":
        assert result["groups"]["drain"]["by_file_size_band"]["2"]["incorrect"] == 1
    report["closed_window"]["issued_by_connection"] = [4, 1]
    with pytest.raises(ValueError, match="admissions do not reconcile"):
        reconcile_http_window(tmp_path, report, 3, scenario, 2, 1)


def test_catalog_receipts_are_checked_against_request_identity_and_phase(tmp_path):
    fixtures = object.__new__(HttpFixtures)
    fixtures.scenario = "catalog"
    fixtures.base = tmp_path / "fixtures"
    corpus = fixtures.base / "measurement"
    corpus.mkdir(parents=True)
    write_rows(
        corpus / CORPUS_FILE,
        [
            ("/catalog?category=cat-a&size=1&page=1", '{"page":1,"items":[]}', "first"),
            ("/catalog?category=cat-a&size=1&page=2", '{"page":2,"items":[1]}', "last"),
        ],
    )
    body = b'{"page":2,"items":[1]}'
    assert fixtures.offered(tmp_path, [2], 1)["issued_by_page_kind"] == {"first": 1, "last": 1}
    write_rows(
        tmp_path / "worker-1.window.tsv",
        [("measured", 0, 0, 0, 0, 0, 0, "", ""), ("drain", 0, 0, 0, 1, 0, 0, "", "")],
    )
    receipt = tmp_path / "worker-1.receipts"
    receipt.write_bytes(b"0\t1\tdrain\t10000\t" + body + b"\0")
    report = transport(3, [2], 0, drain=1, read_errors=1, body_bytes=(0, len(body)))

    def verify(receipts):
        return fixtures.verify(tmp_path, None, receipts, 1, 1)

    result = reconcile_http_window(tmp_path, report, 3, "catalog", 1, 1, verify)
    assert result["correct"] == 0
    assert result["late_correct"] == 1
    original = receipt.read_bytes()
    receipt.write_bytes(original.replace(b"0\t1\t", b"0\t0\t"))
    with pytest.raises(ValueError, match="receipt identity"):
        reconcile_http_window(tmp_path, report, 3, "catalog", 1, 1, verify)
    receipt.write_bytes(original)
    assert json.loads((tmp_path / "catalog-records.json").read_bytes()) == {
        "measured": 0,
        "drain": 1,
    }
    receipt.write_bytes(receipt.read_bytes() * 2)
    with pytest.raises(ValueError, match="receipt identity"):
        reconcile_http_window(tmp_path, report, 3, "catalog", 1, 1, verify)


def test_catalog_requires_a_keyed_receipt_for_every_credited_response(tmp_path):
    write_rows(
        tmp_path / "worker-1.window.tsv",
        [
            ("measured", 0, 1, 0, 0, 3, 3, "100=1", ""),
            ("drain", 0, 0, 0, 0, 0, 0, "", ""),
        ],
    )
    report = transport(3, [1], 1)
    with pytest.raises(ValueError, match="without a keyed receipt"):
        reconcile_http_window(tmp_path, report, 3, "catalog", 1, 1, lambda receipts: list(receipts))


def test_input_accounting_keeps_uneven_connection_lanes(tmp_path):
    manifest = tmp_path / CORPUS_FILE
    write_rows(manifest, [("a", "{}"), ("bb", "{}"), ("ccc", "{}")])
    counts = offered_json(manifest, [4, 1, 0])
    assert counts["request_body_bytes"] == 10
    assert counts["issued_by_size_band"] == {1: 5}


def test_upload_checks_each_persisted_file_and_only_removes_verified_ones(tmp_path):
    uploads = tmp_path / "uploads"
    spool = tmp_path / "spool"
    uploads.mkdir()
    spool.mkdir()
    for name in ("valid", "bad", "linked", "writing"):
        (uploads / f"{name}.bin").write_bytes(b"bytes")
    (spool / "staging").hardlink_to(uploads / "linked.bin")
    target = SimpleNamespace(uploads=uploads, spool=spool, pid=os.getpid())
    session = object.__new__(LocalTargetSession)
    session.target = target
    digest = hashlib.sha256(b"bytes").hexdigest()
    with (uploads / "writing.bin").open("ab"):
        failures = session.verify_uploads(
            [
                (name, 5, "invalid" if name == "bad" else digest)
                for name in ("valid", "bad", "linked", "writing", "missing")
            ]
        )
    assert set(failures) == {"bad", "linked", "writing", "missing"}
    assert "incorrect bytes" in failures["bad"]
    assert "links to spool" in failures["linked"]
    assert "writer still open" in failures["writing"]
    assert "no complete stored file" in failures["missing"]
    assert {file.stem for file in uploads.iterdir()} == {"bad", "linked", "writing"}


def test_cpu_and_lua_capacity_exclude_idle_drain(tmp_path):
    write_rows(
        tmp_path / "worker-1.window.tsv",
        [
            ("measured", 0, 1, 0, 0, 3, 3, "100=1", ""),
            ("drain", 0, 0, 0, 0, 0, 0, "", ""),
        ],
    )
    report = transport(4, [1], 1)
    window = report["closed_window"]
    window["cpu_cutoff"]["process_ns"] = window["cpu_start"]["process_ns"] + 3_900_000_000
    result = reconcile_http_window(tmp_path, report, 4, "health", 1, 1)
    assert result["generator_busy"] == 0.975
    assert "generator_limited" in peak.capacity_diagnostics(result)
    window["cpu_cutoff"]["monotonic_ns"] += 1_000_000_000
    result = reconcile_http_window(tmp_path, report, 4, "health", 1, 1)
    assert result["generator_busy"] == 0.78
    assert result["measurement_cpu_share_upper_bound"] == 0.975
    assert "generator_limited" in peak.capacity_diagnostics(result)
    constrained = reconcile_http_window(tmp_path, report, 4, "health", 1, 1, cpu_capacity=0.5)
    assert constrained["measurement_cpu_share_upper_bound"] == 1.95
    window["measured_max_lua_worker_ns"] = 3_900_000_000
    window["cpu_cutoff"]["process_ns"] = 400_000_010
    result = reconcile_http_window(tmp_path, report, 4, "health", 1, 1)
    assert result["verification_thread_share"] == 0.975
    assert "generator_limited" in peak.capacity_diagnostics(result)


def test_rejects_malformed_health_bytes_and_unresolved_dispositions(tmp_path):
    write_rows(
        tmp_path / "worker-1.window.tsv",
        [
            ("measured", 0, 1, 0, 0, 0, 0, "100=1", ""),
            ("drain", 0, 0, 0, 0, 0, 0, "", ""),
        ],
    )
    report = transport(4, [1], 1)
    with pytest.raises(ValueError, match="verified health response size"):
        reconcile_http_window(tmp_path, report, 4, "health", 1, 1)
    write_rows(
        tmp_path / "worker-1.window.tsv",
        [
            ("measured", 0, 1, 0, 0, 99, 3, "100=1", ""),
            ("drain", 0, 0, 0, 0, 0, 0, "", ""),
        ],
    )
    with pytest.raises(ValueError, match="response bytes do not reconcile"):
        reconcile_http_window(tmp_path, report, 4, "health", 1, 1)
    report["closed_window"].update(cancellations=1, after_drain=1)
    with pytest.raises(ValueError, match="unresolved dispositions"):
        reconcile_http_window(tmp_path, report, 4, "health", 1, 1)


def test_outstanding_work_cannot_exceed_connections_with_admissions(tmp_path):
    evidence = transport(3, [2, 0], 0, drain=2)
    with pytest.raises(ValueError, match="outstanding HTTP requests"):
        reconcile_http_window(tmp_path, evidence, 3, "health", 2, 1)


def test_verified_response_latency_cannot_exceed_its_phase_boundaries(tmp_path):
    write_rows(
        tmp_path / "worker-1.window.tsv",
        [
            ("measured", 0, 1, 0, 0, 3, 3, "400000=1", ""),
            ("drain", 0, 0, 0, 0, 0, 0, "", ""),
        ],
    )
    evidence = transport(3, [1], 1)
    with pytest.raises(ValueError, match="latency exceeds the measured boundary"):
        reconcile_http_window(tmp_path, evidence, 3, "health", 1, 1)
