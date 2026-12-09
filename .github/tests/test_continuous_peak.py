import pytest

from harness.client_load import IdleLimits
from harness.continuous_peak import assess_path, summarize
from harness.message_templates import request_id
from harness.peak_messages import parallel_sender_load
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


def test_passing_path_does_not_add_a_limit():
    reference = {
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
    result = {
        **window(1000),
        "concurrency": 5,
        "goodput": 100,
        "http_message_bytes": {"upload": 20_000, "download": 30_000},
    }
    assess_path(result, "health", {"before": reference, "after": reference})
    assert result["limits"] == []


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
