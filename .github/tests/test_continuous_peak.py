from argparse import Namespace
from contextlib import contextmanager

import pytest

from harness import continuous_peak
from harness.client_load import IdleLimits
from harness.continuous_peak import assess_path, summarize
from harness.message_templates import request_id
from harness.peak_messages import parallel_sender_load
from harness.runtime import read_json, write_json
from harness.window_cpu import target_pressure
from harness.window_quality import TRANSFER_BLOCK_BYTES


def window(count, *, limits=(), verdict="pass"):
    return {
        "verdict": verdict,
        "goodput_count": count,
        "measured_seconds": 10,
        "limits": list(limits),
    }


def test_reports_verified_rate_and_range_across_identical_load_windows():
    measured = summarize([window(900), window(1000), window(1100)], repetitions=3)
    assert measured == {
        "status": "measured",
        "median_goodput": 100,
        "goodput_range": [90, 110],
        "limits": [],
    }


def test_reports_runner_limited_goodput_without_calling_it_a_server_peak():
    measured = summarize(
        [window(1000), window(1100, limits=("generator_limited",)), window(1010)],
        repetitions=3,
    )
    assert measured["status"] == "infrastructure_limited"
    assert measured["median_goodput"] == 101
    assert measured["limits"] == ["generator_limited"]


def test_a_failed_or_missing_window_cannot_be_discarded_to_claim_a_peak():
    assert summarize([window(1000, verdict="verification_failed")], repetitions=3) == {
        "status": "incomplete",
        "median_goodput": None,
        "goodput_range": None,
        "limits": ["verification_failed"],
    }


def reference_path():
    return {
        "small": [100_000] * 5,
        "transfer": {
            side: {
                "verified_bytes": 100 * TRANSFER_BLOCK_BYTES,
                "elapsed_ns": 5_000_000_000,
                "streams": 4,
            }
            for side in ("upload", "download")
        },
    }


def test_passing_path_does_not_add_a_limit():
    reference = reference_path()
    result = {
        **window(1000),
        "concurrency": 5,
        "goodput": 100,
        "http_message_bytes": {"upload": 20_000, "download": 30_000},
    }
    assess_path(result, "health", {"before": reference, "after": reference})
    assert result["limits"] == []


@pytest.mark.parametrize("failure", (None, "warmup", "generator", "pressure", "reference"))
def test_suite_counts_verified_work_and_keeps_evidence_on_failure(tmp_path, monkeypatch, failure):
    class Driver:
        def __init__(self, config, workspace, *, seed, gatling=None):
            self.config, self.seed = config, seed
            assert (gatling is not None) == (config.scenario in ("webhook", "websocket"))

        def prepare(self, endpoint, path, seconds):
            path.mkdir()
            return [endpoint, seconds]

        def run(self, session, command, path, seconds):
            assert command == [session.endpoint, seconds]
            assert seconds == (5 if path.name == "warmup-1" else 10)
            session.windows.append(path.name)
            if failure == "warmup":
                assert path.name == "warmup-1"
                return {"verdict": "verification_failed"}
            if failure == "generator" and path.name == "measurement-1":
                raise OSError("generator unavailable")
            write_json(path / "generator-invocation.json", {"test_invocation": True})
            traffic = {"upload": 20_000, "download": 30_000}
            return {
                **window(seconds * 100),
                "goodput": 100,
                "correct": 950,
                "measured_seconds": seconds,
                "concurrency": self.config.concurrency,
                "http_message_bytes": traffic,
                "estimated_transfer_bytes": traffic,
                "window": {"test_window": True},
            }

    class Session:
        endpoint = "http://127.0.0.1:8080"

        def __init__(self):
            self.windows = []

        @contextmanager
        def running(self, scenario, *, seed):
            assert len(seed) == 32
            yield self.endpoint

        def connection(self, command):
            assert command == "reference"
            return self.running("reference", seed=continuous_peak.DEFAULT_SEED)

        def pressure(self, measurement, invocation):
            assert measurement["window"] == {"test_window": True}
            assert invocation == {"test_invocation": True}
            if failure == "pressure":
                raise OSError("pressure unavailable")
            return {"observed": True}

        def reset_uploads(self):
            return {"files_removed": 0}

        def warm_download_cache(self):
            return {"files": 4, "bytes": 200}

    def sample(endpoint, *, transfer_seconds):
        assert endpoint == Session.endpoint
        assert transfer_seconds == 5
        if failure == "reference":
            raise OSError("reference unavailable")
        return reference_path()

    monkeypatch.setattr(continuous_peak, "ZrkWindows", Driver)
    monkeypatch.setattr(continuous_peak, "MessageWindows", Driver)
    monkeypatch.setattr(continuous_peak, "sample_reference", sample)
    monkeypatch.setattr(continuous_peak, "host_inventory", lambda *args, **kwargs: {})
    config = Namespace(
        scenario="all" if failure is None else "health",
        language="java",
        adapter="javalin",
        repeat=2,
        seed=continuous_peak.DEFAULT_SEED,
        seconds=10,
        warmup_seconds=5,
    )
    report = tmp_path / "report"
    session = Session()
    assert continuous_peak.run_suite(config, report, session, gatling=["java"]) == int(
        failure is not None
    )
    summary = read_json(report / "summary.json")
    if failure == "reference":
        assert summary["failure"]["type"] == "ValueError"
        assert session.windows == []
        assert read_json(report / "reference.json")["before"]["failure"]["type"] == "OSError"
        return
    result = summary["workloads"]
    assert len(result) == (7 if failure is None else 1)
    expected_status, expected_limits = {
        None: ("measured", []),
        "warmup": ("incomplete", ["verification_failed"]),
        "generator": ("incomplete", ["execution_failed"]),
        "pressure": ("infrastructure_limited", ["target_capacity_unconfirmed"]),
    }[failure]
    for name, row in result.items():
        assert row["status"] == expected_status
        assert row["limits"] == expected_limits
        assert len(row["observations"]) == (1 if row["status"] == "incomplete" else 2)
        assert (report / name / "1/evidence.tar.gz.sha256").is_file()
        assert not (report / name / "1/evidence").exists()
    for index in range(0, len(session.windows), 2):
        assert session.windows[index : index + 2] == (
            ["warmup-1"] if failure == "warmup" else ["warmup-1", "measurement-1"]
        )


def test_target_pressure_uses_only_samples_inside_the_traffic_window():
    def row(second, queued):
        tick = second * 1_000_000_000
        return {
            "phase": "measurement-start",
            "clock": {"monotonic_ns": tick},
            "sample_finished_monotonic_ns": tick + 10,
            "resources": {"server_receive_queue": [queued, 4]},
        }

    rows = [row(0, 4), row(2, 0), row(5, 0), row(8, 0), row(10, 4)]
    interval = 1_000_000_000, 9_000_000_000
    cpu = {"clock_ticks_per_second": 100, "lower": 0.3}
    assert target_pressure(rows, interval, cpu, 10)["observed"] is False
    for r in rows[1:4]:
        r["resources"]["server_receive_queue"] = [1, 4]
    assert target_pressure(rows, interval, cpu, 10)["observed"] is True


def test_websocket_slot_stays_occupied_until_the_complete_fanout(tmp_path):
    template = "publish-0000000000000000"
    first, second = (request_id(template, 0, seq) for seq in range(2))
    (tmp_path / "sender.tsv").write_text("0\t0\t100\t100\t5\t20\t0\n")
    (tmp_path / "sender-loop.tsv").write_text("0\tcutoff\t95\t100\n")
    admissions = {first: 0, second: 50}
    writes = {first: 0, second: 50}
    outcomes = {first: (10, "sent"), second: (60, "sent")}

    def replay(completed):
        return parallel_sender_load(
            tmp_path, (0, 100, 110), admissions, outcomes, writes, completed, 1, IdleLimits()
        )

    assert replay({first: 50, second: 100})["qualified"]
    with pytest.raises(ValueError, match="do not follow the serial writer and slots"):
        replay({first: 60, second: 100})


def test_docker_removes_the_allocated_container_on_interruption(monkeypatch):
    from types import SimpleNamespace

    from harness import docker_target

    commands = []

    def docker(*arguments, **_):
        commands.append(arguments)
        return SimpleNamespace(stdout="allocated-id\n")

    monkeypatch.setattr(docker_target, "docker", docker)
    with (
        pytest.raises(KeyboardInterrupt),
        docker_target.container(
            "target-name", "bench-image", [1], "none", "build-volume", ["worker"]
        ) as target,
    ):
        assert target == "allocated-id"
        raise KeyboardInterrupt
    assert commands[-1] == ("rm", "-f", "-v", "allocated-id")
