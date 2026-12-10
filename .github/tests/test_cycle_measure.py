"""Whole-server launch timing, replay and resource diagnostics."""

import pytest


@pytest.mark.parametrize(
    ("updates", "expected"),
    [
        ({}, "pass"),
        ({"wrong": 1}, "verification_failed"),
        ({"errors": {"capture_errors": 1}}, "failed"),
        ({"corpus_exhausted": True}, "fixture_exhausted"),
        ({"target_steal_share": None}, "pass"),
        ({"generator_limit_reasons": ["cpu_limits_unavailable"]}, "generator_limited"),
        ({"exit_code": 1}, "execution_failed"),
        ({"errors": {"http_5xx": 1}, "corpus_exhausted": True}, "failed"),
        ({"target_overload": True, "corpus_exhausted": True}, "failed"),
        ({"exit_code": 1, "corpus_exhausted": True}, "execution_failed"),
        ({"wrong": 1, "corpus_exhausted": True}, "verification_failed"),
    ],
)
def test_capacity_diagnostics_preserve_measurement_and_report_hard_failures(updates, expected):
    from harness.peak import capacity_diagnostics, classify_capacity

    window = {
        "correct": 5,
        "reported_completions": 5,
        "wrong": 0,
        "goodput_count": 5,
        "generator_busy": 0.96,
        "verification_thread_share": 0.94,
        "measurement_cpu_share_upper_bound": 0.95,
        "target_steal_share": 0.1,
        "generator_limit_reasons": ["lua_worker_saturation"],
        **updates,
    }
    assert classify_capacity(window) == expected
    assert "generator_limited" in capacity_diagnostics(window)


@pytest.mark.parametrize("warmup_fails", (False, True))
def test_one_fresh_session_measures_every_workload_at_one_load(tmp_path, monkeypatch, warmup_fails):
    import json
    import tarfile
    from contextlib import contextmanager
    from types import SimpleNamespace

    from harness import cycle_measure
    from harness.evidence_audit import audit_evidence
    from harness.peak import PreparedWindow
    from harness.runtime import Adapter
    from harness.verify import SCENARIOS

    events = []
    order = list(reversed(SCENARIOS))
    profiles = {
        name: {
            "concurrency": 4,
            "load_cpus": [0],
            "seconds": 10,
            "warmup_seconds": 10,
            "later_warmup_seconds": 5,
            "repeat": 1,
            "launches": 6,
        }
        for name in order
    }

    class Session:
        def __init__(self, *args, **kwargs):
            pass

        @contextmanager
        def running_cycle(self, selected, seeds, prepared_build, launch):
            events.append(("open", tuple(selected)))
            try:
                yield "http://benchmark.invalid"
            finally:
                events.append(("close",))

        def warm_download_cache(self):
            return {"files": 129, "bytes": 100}

        def reset_uploads(self):
            events.append(("upload-reset",))
            return {"files_removed": 0}

    class Inputs:
        record = {
            "profiles": profiles,
            "seeds": dict.fromkeys(order, "b" * 32),
            "order_seed": "a" * 32,
        }

        def export_generator_evidence(self, scenario, directory):
            (directory / "build-test.txt").write_text(f"pinned {scenario}")

        def prepare(self, endpoint, destination, scenario, spec):
            name, seconds = spec
            path = destination / name
            path.mkdir()

            def run(session, command, path, seconds):
                events.append((scenario, name, seconds))
                if warmup_fails and scenario == "health" and name == "warmup-1":
                    (path / "zrk.log").write_text(
                        "Connection refused by PRIVATE.\n example.test:8080"
                    )
                    return {"verdict": "verification_failed"}
                return {"verdict": "pass", "goodput": 5, "goodput_count": seconds * 5}

            driver = SimpleNamespace(run=run, connections=4, threads=1, version="test")
            return driver, PreparedWindow(path, seconds, [])

        def release(self, *args):
            pass

    monkeypatch.setattr(cycle_measure, "RemoteTargetSession", Session)
    host = {"by_workload": {name: {"role": "generator", "cpu_ids": [0]} for name in order}}
    code = cycle_measure.measure_launch(
        Adapter("python", "aiohttp"),
        tmp_path,
        object(),
        Inputs(),
        {},
        2,
        order,
        generator_host=host,
        evidence_markers=(b"private.example.test",),
    )
    assert code == int(warmup_fails)
    assert [event for event in events if len(event) == 3] == [
        item
        for position, scenario in enumerate(order)
        for item in ((scenario, "warmup-1", 5 if position else 10), (scenario, "measurement-1", 10))
        if not (warmup_fails and item[:2] == ("health", "measurement-1"))
    ]
    assert events[0] == ("open", tuple(order))
    assert events[-1] == ("close",)
    assert len([e for e in events if e == ("upload-reset",)]) == 2
    retained = tmp_path / "evidence.tar.gz"
    audit_evidence(retained, (b"private.example.test",))
    with tarfile.open(retained) as archive:

        def read(name):
            return json.load(archive.extractfile("evidence/" + name))

        assert read("launch.json")["order"] == order
        assert set(read("launch.json")["phases"]["workloads"]) == set(order)
        if warmup_fails:
            log = archive.extractfile("evidence/workloads/health/windows/warmup-1/zrk.log")
            assert log.read() == b"Connection refused by [redacted]:8080"
        for position, scenario in enumerate(order):
            prefix = f"workloads/{scenario}/"
            assert (
                archive.extractfile("evidence/" + prefix + "build-test.txt").read()
                == f"pinned {scenario}".encode()
            )
            assert "fixture_rate" not in read(prefix + "profile.json")
            assert read(prefix + "profile.json")["warmup_seconds"] == (5 if position else 10)
            expected_windows = []
            if not (warmup_fails and scenario == "health"):
                expected_windows.append(
                    {
                        "evidence": "windows/measurement-1/window.json",
                        "verdict": "pass",
                        "goodput": 5,
                    }
                )
            assert read(prefix + "result.json")["windows"] == expected_windows
            assert read(prefix + "generator-host.json")["cpu_ids"] == [0]
