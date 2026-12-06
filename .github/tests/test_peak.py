"""Verify the fixed-profile runner and workload response correlation."""

import base64
import json
import subprocess
from contextlib import contextmanager
from functools import partial
from types import SimpleNamespace

import pytest

from harness import peak
from harness.__main__ import arguments
from harness.__main__ import main as harness_main
from harness.corpus import CORPUS_FILE, read_rows, write_rows
from harness.peak import classify_capacity, sharded_events
from harness.peak_messages import room_report, webhook_report
from harness.runtime import write_json

RUN_ARGUMENTS = (
    "--language",
    "python",
    "--adapter",
    "aiohttp",
    "--scenario",
    "health",
    "--concurrency",
    "16",
    "--target-cpus",
    "0",
    "--load-cpus",
    "1",
    "--warmup-seconds",
    "5",
    "--seconds",
    "4",
    "--repeat",
    "3",
)


def test_run_and_peak_select_the_same_interface():
    assert arguments(["run", *RUN_ARGUMENTS]) == arguments(["peak", *RUN_ARGUMENTS])
    with pytest.raises(SystemExit) as error:
        arguments(["run", *RUN_ARGUMENTS, "--concurrency", "8,16"])
    assert error.value.code == 2


def test_closed_loop_keeps_latency_as_evidence():
    window = {
        "wrong": 0,
        "correct": 5,
        "reported_completions": 5,
        "generator_busy": 0.1,
        "p95_ms": 250,
        "target_steal_share": 0.0,
    }
    assert classify_capacity(window) == "pass"
    assert classify_capacity({**window, "target_steal_share": None}) == "target_steal_unavailable"
    assert classify_capacity({**window, "target_overload": True}) == "failed"
    assert classify_capacity({**window, "corpus_exhausted": True}) == "generator_limited"


@pytest.mark.parametrize("has_responses", (False, True))
def test_webhook_generator_failure_with_a_log_is_preserved(tmp_path, monkeypatch, has_responses):
    def run(_session, _command, log, _timeout, _cpus):
        reports = log.parent / "gatling/run"
        reports.mkdir(parents=True)
        (reports / "simulation.log").touch()
        if has_responses:
            window = log.parent / "measurement"
            window.mkdir()
            expected = {"accepted": True, "eventId": "valid"}
            write_rows(
                window / "corpus.tsv", [("valid", 200, "signature", json.dumps(expected), "{}")]
            )
            write_rows(
                window / "received.tsv",
                [("valid", 400, encoded({}), 1_000_000_000, 1_002_000_000, 2, "false")],
            )
            write_rows(window / "admitted.tsv", [("valid", 1_000_000_000)])
            write_rows(window / "window.tsv", [(1_000_000_000, 5_000_000_000, 5_000_000_000)])
        return {
            "exit_code": 1,
            "generator_busy": 0.1,
            "target_before": {"cpu_seconds": 1, "monotonic_ns": 1_000_000_000},
            "target_after": {"cpu_seconds": 3, "cpu_capacity": 1, "monotonic_ns": 4_000_000_000},
        }

    monkeypatch.setattr(peak, "check_cpu_cores", lambda _: None)
    monkeypatch.setattr(peak, "build_gatling", lambda *_: ("java",))
    monkeypatch.setattr(peak, "prepare_messages", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(peak, "run_generator", run)
    config = SimpleNamespace(scenario="webhook", load_cpus=(1,), concurrency=6, fixture_rate=10)
    driver = peak.MessageWindows(config, tmp_path)
    window = tmp_path / "measurement"

    prepared = peak.prepare_window(driver, "http://target.example:8080", window, 4)
    result = peak.record_window(driver, None, prepared)

    if has_responses:
        assert (result["verdict"], result["exit_code"], result["wrong"]) == (
            "verification_failed",
            1,
            1,
        )
    else:
        assert result["verdict"] == "execution_failed"
        assert result["goodput"] is None
        assert "Gatling exited 1" in result["failure"]["message"]
    assert json.loads((window / "window.json").read_bytes())["verdict"] == result["verdict"]


@pytest.mark.parametrize(
    ("warmup_verdict", "measurements", "postflight_fails", "expected_status", "expected_goodput"),
    [
        (
            "pass",
            (("pass", 100), ("generator_limited", 999), ("pass", 120)),
            False,
            "measured",
            110,
        ),
        (
            "pass",
            (("pass", 100), ("verification_failed", 999), ("pass", 120)),
            False,
            "verification_failed",
            110,
        ),
        ("pass", (("pass", 100), ("execution_failed", None)), False, "execution_failed", 100),
        ("pass", (("pass", 100), ("pass", 110), ("pass", 130)), True, "execution_failed", 110),
        ("generator_limited", (), False, "warmup_failed", None),
    ],
)
def test_run_warms_and_measures_one_profile(
    tmp_path,
    monkeypatch,
    warmup_verdict,
    measurements,
    postflight_fails,
    expected_status,
    expected_goodput,
):
    calls = []

    class Session:
        @contextmanager
        def running(self, scenario, *, seed):
            assert scenario == "health"
            assert seed == "0" * 32
            yield "http://target.example:8080"
            if postflight_fails:
                raise AssertionError("postflight failed")

    class Windows:
        version = "zrk 3.0.5"
        seed = "0" * 32
        threads = 1
        connections = 16

        def __init__(self, config, _workspace):
            assert config.concurrency == self.connections

        def prepare(self, endpoint, path, seconds):
            assert endpoint == "http://target.example:8080"
            calls.append(("prepare", path.name, seconds))
            path.mkdir()
            return (path.name, seconds)

        def run(self, target, command, path, seconds):
            assert isinstance(target, Session)
            assert command == (path.name, seconds)
            calls.append(("run", path.name, seconds))
            if path.name.startswith("warmup-"):
                verdict, goodput = warmup_verdict, 9_000
            else:
                verdict, goodput = measurements[int(path.name.split("-")[-1]) - 1]
            if verdict == "execution_failed":
                raise subprocess.TimeoutExpired("generator", seconds)
            window = {"verdict": verdict, "goodput": goodput}
            write_json(path / "window.json", window)
            return window

    def factory(adapter, workspace, cpus, *, load_cpus):
        assert (adapter.language, adapter.name) == ("python", "aiohttp")
        assert workspace.parent == tmp_path
        assert (cpus, load_cpus) == ((0,), (1,))
        return Session()

    monkeypatch.setattr(peak, "ZrkWindows", Windows)
    monkeypatch.setattr(peak, "measure_peak", partial(peak.measure_peak, session_factory=factory))
    result = harness_main(["run", *RUN_ARGUMENTS, "--out", str(tmp_path)])
    assert result == int(expected_status != "measured")
    expected_calls = []
    for attempt in range(1, max(1, len(measurements)) + 1):
        expected_calls.extend(
            [
                ("prepare", f"measurement-{attempt}", 4),
                ("prepare", f"warmup-{attempt}", 5),
                ("run", f"warmup-{attempt}", 5),
            ]
        )
        if measurements:
            expected_calls.append(("run", f"measurement-{attempt}", 4))
    assert calls == expected_calls
    (report_path,) = tmp_path.glob("*/evidence/result.json")
    outcome = json.loads(report_path.read_bytes())
    assert outcome["status"] == expected_status
    assert outcome["median_goodput"] == expected_goodput
    assert [row["verdict"] for row in outcome["windows"]] == [row[0] for row in measurements]
    assert all((report_path.parent / row["evidence"]).is_file() for row in outcome["windows"])
    for attempt in range(1, len(measurements) + 1):
        windows = report_path.parent / "windows"
        measured = windows / f"measurement-{attempt}"
        warmup = windows / f"warmup-{attempt}"
        prepared = json.loads((measured / "preparation.json").read_bytes())["end"]
        warmup_times = json.loads((warmup / "phase.json").read_bytes())
        measurement_start = json.loads((measured / "phase.json").read_bytes())["start"]
        assert prepared["monotonic_ns"] <= warmup_times["start"]["monotonic_ns"]
        assert warmup_times["end"]["monotonic_ns"] <= measurement_start["monotonic_ns"]
    if postflight_fails:
        assert outcome["failure"]["message"] == "postflight failed"
    assert (report_path.parent.parent / "evidence.tar.gz").is_file()
    profile = json.loads(report_path.with_name("profile.json").read_bytes())
    assert profile["schema"] == 1
    assert (profile["mode"], profile["concurrency"], profile["repetitions"]) == (
        "closed-loop",
        16,
        3,
    )


def test_target_snapshot_precedes_generator_evidence_write(tmp_path, monkeypatch):
    calls = []

    def sample(_phase):
        assert not (tmp_path / "generator-invocation.json").exists()
        calls.append("snapshot")
        return {"cpu_seconds": len(calls)}

    def use_generator(*_args, **_kwargs):
        calls.append("generator")
        return {
            "exit_code": 0,
            "cpu_seconds": 0.1,
            "peak_rss_kib": 1024,
            "scope": "fixture",
            "observed_exit": peak.timestamp(),
        }

    monkeypatch.setattr(peak, "launch_generator", use_generator)
    session = SimpleNamespace(ready=lambda: None, sample=sample)
    result = peak.run_generator(session, ["generator"], tmp_path / "generator.log", 1, (0,))
    assert calls == ["snapshot", "generator", "snapshot"]
    assert (result["target_before"]["cpu_seconds"], result["target_after"]["cpu_seconds"]) == (1, 3)
    invocation = json.loads((tmp_path / "generator-invocation.json").read_bytes())
    assert invocation["start"]["monotonic_ns"] <= invocation["end"]["monotonic_ns"]


@pytest.mark.parametrize("missing", (False, True))
def test_download_reads_its_corpus_before_each_phase(tmp_path, monkeypatch, missing):
    calls = []
    fixtures = tmp_path / "fixtures"
    files = fixtures / "files"
    files.mkdir(parents=True)
    context = tmp_path / "target"
    (context / "download").mkdir(parents=True)
    write_rows(context / "download" / CORPUS_FILE, [("test.bin", 3, "digest")])
    if not missing:
        (files / "test.bin").write_bytes(b"abc")

    class Session:
        target = SimpleNamespace(fixtures=fixtures, context=context)

        @contextmanager
        def running(self, _scenario, *, seed):
            yield "http://target.example:8080"

        def warm_download_cache(self):
            calls.append("cache")
            return peak.LocalTargetSession.warm_download_cache(self)

    class Windows:
        version = "zrk 3.0.5"
        seed = "0" * 32
        threads = 1
        connections = 16

        def __init__(self, _config, _workspace):
            pass

        def prepare(self, _endpoint, path, _seconds):
            path.mkdir()
            calls.append(f"prepare {path.name}")
            return []

        def run(self, _session, _command, path, _seconds):
            calls.append(f"run {path.name}")
            result = {"verdict": "pass", "goodput": 1}
            write_json(path / "window.json", result)
            return result

    monkeypatch.setattr(peak, "ZrkWindows", Windows)
    monkeypatch.setattr(
        peak,
        "measure_peak",
        partial(peak.measure_peak, session_factory=lambda *_, **_kw: Session()),
    )
    result = harness_main(
        ["run", *RUN_ARGUMENTS, "--scenario", "download", "--repeat", "1", "--out", str(tmp_path)]
    )
    assert result == int(missing)
    assert calls[:3] == ["prepare measurement-1", "prepare warmup-1", "cache"]
    (report,) = tmp_path.glob("*/evidence/windows/warmup-1/download-cache.json")
    cache = json.loads(report.read_bytes())
    assert cache["start"]["monotonic_ns"] <= cache["end"]["monotonic_ns"]
    if missing:
        assert len(calls) == 3
        assert cache["failure"]["type"] == "FileNotFoundError"
    else:
        assert calls[3:] == ["run warmup-1", "cache", "run measurement-1"]
        assert (report.parent.parent / "measurement-1/download-cache.json").is_file()
        assert (cache["files"], cache["bytes"]) == (1, 3)


def encoded(value):
    return base64.b64encode(json.dumps(value).encode()).decode()


def test_webhook_checks_each_signature_class(tmp_path):
    directory = tmp_path / "measurement"
    directory.mkdir()
    accepted = {"accepted": True, "eventId": "valid"}
    rejected = {"error": "invalid_signature"}
    write_rows(
        directory / "corpus.tsv",
        [
            ("valid", 200, "signature", json.dumps(accepted), "{}"),
            ("invalid", 403, "wrong", json.dumps(rejected), "{}"),
        ],
    )
    actual = [
        ("valid", 200, encoded(accepted), 1000, 1002, 2, "true"),
        ("invalid", 403, encoded(rejected), 1100, 1114, 14, "true"),
    ]
    write_rows(directory / "received.tsv", actual)
    window = webhook_report(tmp_path, 2)
    assert (window["correct"], window["wrong"], window["p95_ms"]) == (2, 0, 14)

    actual[1] = ("invalid", 200, encoded(accepted), 1100, 1101, 1, "false")
    write_rows(directory / "received.tsv", actual)
    window = webhook_report(tmp_path, 2)
    assert (window["correct"], window["wrong"]) == (1, 1)


def test_closed_webhook_window_reconciles_every_admission(tmp_path):
    directory = tmp_path / "measurement"
    directory.mkdir()
    start, cutoff, drained = 1_000_000_000, 3_000_000_000, 5_000_000_000
    write_rows(directory / "window.tsv", [(start, cutoff, drained)])
    rejection = {"error": "invalid_signature"}
    cases = [
        ("ok", 200, {"accepted": True, "eventId": "ok"}, cutoff - 1, "true"),
        ("wrong-status", 200, rejection, cutoff - 1, "false"),
        ("failed", "-", {}, cutoff - 1, "false"),
        ("at-cutoff", 403, rejection, cutoff, "true"),
        ("late-bad-body", 403, {"error": "unexpected"}, cutoff + 1, "true"),
        ("late-failure", "-", {}, cutoff + 2, "false"),
    ]
    expected_rejection = {"wrong-status", "at-cutoff", "late-bad-body"}
    ids = [row[0] for row in cases] + ["unresolved", "not-admitted"]
    write_rows(
        directory / "corpus.tsv",
        [
            (
                id_,
                403 if id_ in expected_rejection else 200,
                "sig",
                json.dumps(
                    rejection if id_ in expected_rejection else {"accepted": True, "eventId": id_}
                ),
                '{"v":"é"}',
            )
            for id_ in ids
        ],
    )
    write_rows(directory / "admitted.tsv", [(id_, start) for id_ in ids if id_ != "not-admitted"])
    responses = [
        (
            id_,
            status,
            encoded(body),
            start,
            done,
            1,
            ok,
        )
        for id_, status, body, done, ok in cases
    ]
    write_rows(directory / "received.tsv", list(reversed(responses)))
    report = webhook_report(tmp_path, 2, closed=True)
    assert report["window"] == {"start_ns": start, "cutoff_ns": cutoff, "drain_end_ns": drained}
    # All seven admitted request bodies count. Only the two HTTP responses before cutoff count.
    responses_bytes = sum(len(base64.b64decode(row[2])) for row in responses[:2])
    assert report["estimated_transfer_bytes"] == {
        "upload": 7 * (10 + 256),
        "download": responses_bytes + 2 * 256,
    }
    assert report["issued"] == 7
    assert (report["correct"], report["incorrect"], report["terminal_failures"]) == (1, 1, 1)
    assert report["outstanding_at_cutoff"] == 4
    assert (report["late_correct"], report["late_incorrect"], report["late_terminal_failures"]) == (
        1,
        1,
        1,
    )
    assert report["unresolved_after_drain"] == 1
    assert report["correct_completion_share"] == 1 / 7
    assert report["groups"]["valid"]["issued"] == 4
    assert report["groups"]["invalid"]["issued"] == 3
    assert report["groups"]["invalid"]["late_correct"] == 1
    assert report["errors"] == {"no_http_result": 2, "unresolved_after_drain": 1}
    assert not report["corpus_exhausted"]

    ambiguous = [
        *responses,
        ("ok", 500, encoded({}), start, cutoff - 2, 1, "false"),
        ("not-admitted", 200, encoded({}), start, cutoff, 2, "true"),
    ]
    for order in (ambiguous, reversed(ambiguous)):
        write_rows(directory / "received.tsv", order)
        report = webhook_report(tmp_path, 2, closed=True)
        assert report["evidence_discrepancies"] == {
            "terminal_without_admission": 1,
            "duplicate_terminal": 1,
        }
        assert report["correct_completion_share"] is None
        assert report["correct"] == 0
        assert report["wrong"] == 4
        assert report["unresolved_after_drain"] == 2

    write_rows(directory / "admitted.tsv", [("ok", start)])
    write_rows(directory / "received.tsv", responses[:1])
    report = webhook_report(tmp_path, 2, closed=True)
    assert report["incomplete_workload_mix"]
    assert report["goodput_unit"] == "verified_webhooks/s"
    assert peak.classify_capacity({**report, "generator_busy": 0.1}) == "incomplete_workload_mix"

    available = {"ok", "at-cutoff"}
    fixtures = read_rows(directory / "corpus.tsv")
    write_rows(directory / "corpus.tsv", [row for row in fixtures if row[0] in available])
    write_rows(directory / "admitted.tsv", [("ok", start), ("at-cutoff", start)])
    write_rows(directory / "received.tsv", [row for row in responses if row[0] in available])
    report = webhook_report(tmp_path, 2, closed=True)
    assert (report["issued"], report["correct"], report["late_correct"]) == (2, 1, 1)
    assert peak.classify_capacity({**report, "generator_busy": 0.1}) == "generator_limited"

    write_rows(directory / "admitted.tsv", [("ok", cutoff)])
    with pytest.raises(ValueError, match="Unreconciled webhook admission"):
        webhook_report(tmp_path, 2, closed=True)


def test_room_reconciliation_requires_each_recipient_and_catches_leaks(tmp_path):
    write_rows(tmp_path / "rooms.tsv", [("alpha", "beta", "empty")])
    write_rows(
        tmp_path / "subscriptions.tsv",
        [
            (peer, encoded({"type": "subscribed", "room": room}))
            for peer, room in (("a", "alpha"), ("b", "alpha"), ("c", "beta"))
        ],
    )
    publish = {"type": "publish", "room": "alpha", "id": "test", "payload": "body"}
    write_rows(tmp_path / "closed.tsv", [])
    write_rows(tmp_path / "corpus.tsv", [("measured", "test", "alpha", json.dumps(publish))])
    write_rows(tmp_path / "published.tsv", [("test", 1_000_000_000, 1_000_000_000)])
    message = encoded({**publish, "type": "message"})
    received = [
        ("publisher", 1_002_000_000, encoded({"type": "published", "id": "test", "recipients": 2})),
        ("a", 1_001_000_000, message),
    ]
    write_rows(tmp_path / "received.tsv", received)
    window = room_report(tmp_path, 2)
    assert (window["correct"], window["wrong"]) == (0, 0)
    write_rows(tmp_path / "closed.tsv", [("publisher", 1013)])
    assert room_report(tmp_path, 2)["target_overload"]
    received.extend((("b", 1_003_000_000, message), ("observer", 1_004_000_000, message)))
    write_rows(tmp_path / "received.tsv", received)
    window = room_report(tmp_path, 2)
    assert (window["correct"], window["wrong"], window["p95_ms"]) == (1, 1, 3)
    summary = peak.finish_window(
        {
            **window,
            "concurrency": 1,
            "generator_busy": 0.1,
            "target_before": {"cpu_seconds": 1, "monotonic_ns": 1_000_000_000},
            "target_after": {"cpu_seconds": 2, "cpu_capacity": 1, "monotonic_ns": 4_000_000_000},
        },
        tmp_path,
    )
    assert (summary["goodput_count"], summary["goodput"]) == (2, 1)


def test_json_shards_have_disjoint_receipts_and_the_same_mean_payload(tmp_path):
    shards = tmp_path / "shards"
    sharded_events(shards, "0123456789abcdef0123456789abcdef", (256, 256))
    receipts = set()
    for path in sorted(shards.glob("*.tsv")):
        rows = [line.split(b"\t") for line in path.read_bytes().splitlines()]
        assert len(rows) == 256
        assert sum(len(body) for body, _ in rows) == 256 * 5490
        for body, receipt in rows:
            key = json.loads(receipt)["idSum"]
            assert key not in receipts
            assert key == sum(event["id"] for event in json.loads(body)["events"])
            receipts.add(key)


def test_room_report_reconciles_publish_and_delivery_windows(tmp_path):
    start, cutoff, drain_end = 1_000_000_000, 3_000_000_000, 4_000_000_000
    write_rows(tmp_path / "rooms.tsv", [("alpha", "beta", "empty")])
    write_rows(
        tmp_path / "subscriptions.tsv",
        [
            (peer, encoded({"type": "subscribed", "room": room}))
            for peer, room in (("a", "alpha"), ("b", "alpha"), ("c", "beta"))
        ],
    )
    fixtures = {
        id_: {"type": "publish", "room": room, "id": id_, "payload": id_}
        for id_, room in (
            ("boundary", "beta"),
            ("partial", "alpha"),
            ("failed", "beta"),
            ("empty", "empty"),
            ("timed-out", "beta"),
            ("unissued", "alpha"),
        )
    }

    # The driver sends the original serialized text, including optional whitespace.
    fixtures["partial"]["payload"] = "x" * 1700
    publish_text = {key: json.dumps(body) + " " for key, body in fixtures.items()}

    def ack(id_, recipients, when):
        return (
            "publisher",
            when,
            encoded({"type": "published", "id": id_, "recipients": recipients}),
        )

    def delivery(id_, who, when):
        return who, when, encoded({**fixtures[id_], "type": "message"})

    write_rows(
        tmp_path / "corpus.tsv",
        [("measured", id_, body["room"], publish_text[id_]) for id_, body in fixtures.items()],
    )
    write_rows(tmp_path / "window.tsv", [(start, cutoff, drain_end)])
    write_rows(tmp_path / "admitted.tsv", [(key, start) for key in fixtures if key != "unissued"])
    write_rows(
        tmp_path / "send-outcomes.tsv",
        [
            ("boundary", start + 10, "sent"),
            ("partial", start + 20, "sent"),
            ("failed", start + 30, "failed"),
            ("empty", start + 40, "sent"),
            ("timed-out", cutoff + 11, "timeout"),
        ],
    )
    write_rows(tmp_path / "socket-events.tsv", [("a", drain_end - 1, "close", "1013")])
    receipts = [
        ack("boundary", 1, cutoff - 2),
        ack("partial", 2, cutoff - 2),
        ack("empty", 0, cutoff),
        ack("timed-out", 1, cutoff + 1),
        delivery("boundary", "c", cutoff),
        delivery("partial", "a", cutoff - 1),
        delivery("timed-out", "c", cutoff + 2),
    ]
    write_rows(tmp_path / "received.tsv", receipts)
    report = room_report(tmp_path, 2, closed=True)
    assert report["window"] == {"start_ns": start, "cutoff_ns": cutoff, "drain_end_ns": drain_end}
    assert (report["issued"], report["correct"], report["late_correct"]) == (5, 0, 3)
    assert (report["outstanding_at_cutoff"], report["missing_after_drain"]) == (5, 2)
    assert report["correct_completion_share"] == 0
    assert report["estimated_transfer_bytes"] == {
        "upload": sum(len(publish_text[key].encode()) for key in ("boundary", "partial", "empty"))
        + 6
        + 8
        + 6,
        "download": sum(len(base64.b64decode(raw)) for _, when, raw in receipts if when < cutoff)
        + 2
        + 2
        + 4,
    }
    assert report["target_overload"]
    assert report["groups"]["acknowledgments"]["correct"] == 2
    deliveries = report["groups"]["deliveries"]
    assert (deliveries["expected"], deliveries["correct"], deliveries["late_correct"]) == (5, 1, 2)
    assert (deliveries["outstanding_at_cutoff"], deliveries["missing_after_drain"]) == (4, 2)
    assert deliveries["correct_completion_share"] == 0.2
    assert report["verified_deliveries_per_second"] == 0.5
    assert report["goodput_unit"] == "verified_subscriber_deliveries/s"
    peak.finish_window(
        {
            **report,
            "concurrency": 1,
            "generator_busy": 0.1,
            "target_before": {"cpu_seconds": 1, "monotonic_ns": start},
            "target_after": {"cpu_seconds": 2, "cpu_capacity": 1, "monotonic_ns": drain_end},
        },
        tmp_path,
    )
    summary = json.loads((tmp_path / "window.json").read_bytes())
    assert (summary["correct"], summary["goodput_count"], summary["goodput"]) == (0, 1, 0.5)
    assert summary["verdict"] == "failed"
    assert report["local_send_outcomes"] == {
        "sent": 3,
        "failed": 1,
        "timeout": 1,
        "outstanding_at_cutoff": 1,
        "unresolved": 0,
    }
    excessive_nesting = '{"id":"failed","recipients":' + "[" * 100_000 + "1" + "]" * 100_000 + "}"
    write_rows(
        tmp_path / "received.tsv",
        [
            delivery("partial", "a", cutoff + 2),
            *receipts,
            delivery("partial", "b", drain_end),
            delivery("partial", "observer", cutoff + 1),
            ack("failed", True, cutoff - 1),
            ack("unissued", 2, cutoff - 1),
            ack("failed", 1, start),
            ("publisher", cutoff + 3, "not base64"),
            ("publisher", cutoff + 3, base64.b64encode(excessive_nesting.encode()).decode()),
        ],
    )
    report = room_report(tmp_path, 2, closed=True)
    assert report["correct_completion_share"] is None
    assert report["groups"]["deliveries"]["correct_completion_share"] is None
    assert report["groups"]["deliveries"]["correct"] == 1
    assert report["frame_discrepancies"] == {
        "duplicate_delivery": 1,
        "after_capture": 1,
        "wrong_recipient": 1,
        "wrong_acknowledgment": 1,
        "frame_without_admission": 2,
        "malformed_frame": 2,
    }
    assert report["wrong"] == 8

    failed_bytes = report["estimated_transfer_bytes"]["download"]
    with (tmp_path / "received.tsv").open("a") as log:
        payload = base64.b64encode(b"!" * 1024).decode()
        log.write(f"publisher\t{cutoff - 1}\t{payload}\n")
    malformed = room_report(tmp_path, 2, closed=True)
    assert malformed["estimated_transfer_bytes"]["download"] == failed_bytes + 1024 + 4
    assert malformed["wrong"] == report["wrong"] + 1

    write_rows(tmp_path / "admitted.tsv", [("boundary", cutoff)])
    with pytest.raises(ValueError, match="Unreconciled WebSocket admission"):
        room_report(tmp_path, 2, closed=True)


def test_websocket_driver_uses_built_cli_and_fixed_acknowledgment_depth(tmp_path, monkeypatch):
    monkeypatch.setattr(peak, "check_cpu_cores", lambda _: None)
    monkeypatch.setattr(peak, "build_gatling", lambda *_: ("java", "-cp", "message-drivers"))
    monkeypatch.setattr(peak, "prepare_messages", lambda *_args, **_kwargs: None)
    config = SimpleNamespace(scenario="websocket", load_cpus=(2,), concurrency=11, fixture_rate=80)
    driver = peak.MessageWindows(config, tmp_path)
    path = tmp_path / "measurement-1"
    assert driver.prepare("http://target.example:8080", path, 4) == [
        "taskset",
        "-c",
        "2",
        "java",
        "-cp",
        "message-drivers",
        "bench.runner.RoomPeak",
        path,
        "ws://target.example:8080/ws",
        "4",
        "11",
    ]

    doubled = driver.doubled_load()
    assert doubled.prepare("http://target.example:8080", tmp_path / "probe-1", 4)[-1] == "22"
    assert driver.config.concurrency == 11
    assert doubled.connections == driver.connections == 5


def test_websocket_verdict_uses_deliveries_as_the_scored_unit():
    window = {
        "generator_busy": 0.1,
        "target_steal_share": 0.0,
        "wrong": 0,
        "correct": 0,
        "reported_completions": 0,
    }
    assert classify_capacity({**window, "goodput_count": 5}) == "pass"
    assert (
        classify_capacity({**window, "correct": 1, "reported_completions": 1, "goodput_count": 0})
        == "no_completions"
    )


def test_remote_prepares_one_pair_at_a_time_and_checks_remaining_lease(tmp_path, monkeypatch):
    endpoint = "http://target.example:8080"
    active = False
    events = []

    @contextmanager
    def running(_scenario, *, seed):
        nonlocal active
        assert seed == "fixed"
        active = True
        events.append("ready")
        try:
            yield endpoint
        finally:
            active = False

    def prepare(origin, path, _seconds):
        assert origin == endpoint
        events.append((path.name, active))
        path.mkdir()
        return []

    def measured(_session, _command, path, _seconds):
        assert active
        events.append(path.name)
        return {"verdict": "pass", "goodput": 12}

    config = SimpleNamespace(scenario="health", repeat=2, seconds=10)
    windows = SimpleNamespace(prepare=prepare, run=measured, seed="fixed")
    profile = SimpleNamespace(benchmark_endpoint=endpoint, lease_seconds=900)
    target = SimpleNamespace(running=running)
    (tmp_path / "evidence/windows").mkdir(parents=True)
    peak.run_windows(config, tmp_path, target, windows, 15, [], [], target=profile)
    assert events == [
        ("measurement-1", False),
        ("warmup-1", False),
        "ready",
        "warmup-1",
        "measurement-1",
        ("measurement-2", True),
        ("warmup-2", True),
        "warmup-2",
        "measurement-2",
    ]
    retry = tmp_path / "short-lease"
    (retry / "evidence/windows").mkdir(parents=True)
    events.clear()
    times = iter((0, 60, 60, 100))
    monkeypatch.setattr(peak, "monotonic", lambda: next(times))
    profile.lease_seconds = 250
    with pytest.raises(ValueError, match="fixture preparation"):
        peak.run_windows(config, retry, target, windows, 15, [], [], target=profile)
    assert events == [("measurement-1", False), ("warmup-1", False), "ready"]


@pytest.mark.parametrize(
    ("failed_phase", "expected"),
    [("warmup-probe-1", "warmup_failed"), ("probe-1", "verification_failed"), (None, "pass")],
)
def test_probe_failure_preserves_baselines_and_reports_launch_outcome(
    tmp_path, monkeypatch, failed_phase, expected
):
    calls = []

    class Driver:
        version = "fixture"
        threads = 1
        seed = "0" * 32

        def __init__(self, config, workspace):
            self.connections = config.concurrency

        doubled_load = peak.ZrkWindows.doubled_load

        def prepare(self, endpoint, path, seconds):
            path.mkdir()
            return []

        def run(self, session, command, path, seconds):
            calls.append((path.name, self.connections))
            verdict = "verification_failed" if path.name == failed_phase else "pass"
            return {"verdict": verdict, "goodput": 5}

    class Session:
        @contextmanager
        def running(self, scenario, *, seed):
            yield "http://localhost:8080"

    monkeypatch.setattr(peak, "ZrkWindows", Driver)
    monkeypatch.setattr(
        peak, "measure_peak", partial(peak.measure_peak, session_factory=lambda *a, **k: Session())
    )
    result = harness_main(
        [
            "run",
            *RUN_ARGUMENTS,
            "--repeat",
            "2",
            "--probe-order",
            "probe-first",
            "--out",
            str(tmp_path),
        ]
    )
    assert result == int(failed_phase is not None)
    outcome = json.loads(next(tmp_path.glob("*/evidence/result.json")).read_text())
    assert outcome["status"] == ("concurrency_probe_failed" if failed_phase else "measured")
    assert [w["verdict"] for w in outcome["concurrency_probes"]] == [expected, "pass"]
    assert [w["goodput"] for w in outcome["windows"]] == [5, 5]
    assert calls == (
        [("warmup-probe-1", 32)]
        + ([] if failed_phase == "warmup-probe-1" else [("probe-1", 32)])
        + [
            ("warmup-1", 16),
            ("measurement-1", 16),
            ("warmup-2", 16),
            ("measurement-2", 16),
            ("warmup-probe-2", 32),
            ("probe-2", 32),
        ]
    )
