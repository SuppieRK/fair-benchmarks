"""Verify resource capture with finite local processes, without benchmark traffic."""

import json
import os
import signal
import subprocess
import sys
import time
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from harness import peak, resource_timeline
from harness.host_inventory import mount_inventory
from harness.lifecycle import Target, prepare_fixtures
from harness.process_control import ObservedChild
from harness.resource_timeline import ResourceTimeline, clock_anchor
from harness.target_session import LocalTargetSession


def events(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def fake_target():
    def sample(_phase):
        return {"cpu_seconds": 0.01, **clock_anchor()}

    return SimpleNamespace(ready=lambda: None, sample=sample)


def test_periodic_samples_keep_process_and_host_scopes(tmp_path):
    path = tmp_path / "resources.ndjson"

    def warmup_sample(row):
        return row["kind"] == "sample" and row["phase"] == "warmup"

    with ResourceTimeline(path, interval=0.01).recording() as recording:
        recording.mark("warmup", pid=os.getpid())
        deadline = time.monotonic() + 2
        while True:
            with recording.lock:
                if any(map(warmup_sample, events(path))):
                    break
            assert time.monotonic() < deadline
            time.sleep(0.01)
    rows = events(path)
    assert rows[0]["phase"] == "baseline"
    assert rows[-1]["phase"] == "shutdown"
    sample = next(filter(warmup_sample, rows))
    process = sample["values"]["workload_process"]
    assert process["pid"] == os.getpid()
    assert process["start_time_ticks"] > 0
    assert process["peak_rss_kib"] >= process["rss_kib"] > 0
    assert sample["sample_finished_monotonic_ns"] >= sample["clock"]["monotonic_after_ns"]
    assert sample["values"]["workload_session"]["live_rss_kib_sum"] >= process["rss_kib"]
    assert "cpu" in sample["values"]["host_cpu_ticks"]
    assert "tcp_counters" in sample["values"]
    assert "potentially shared" in sample["cgroup_scope"]


def test_generator_exit_retains_cpu_and_peak_even_without_periodic_sample(tmp_path):
    log = tmp_path / "generator.log"
    program = """
data = bytearray(96 * 1024 * 1024)
data[::4096] = b"x" * (len(data) // 4096)
raise SystemExit(7)
"""
    result = peak.run_generator(fake_target(), [sys.executable, "-c", program], log, 3, (0,))
    assert result["exit_code"] == 7
    assert result["generator_peak_rss_kib"] >= 96 * 1024
    assert result["generator_cpu_seconds"] > 0
    rows = events(tmp_path / "generator-resources.ndjson")
    assert [row["phase"] for row in rows if row["kind"] == "phase"] == [
        "baseline",
        "measurement",
        "exit",
        "shutdown",
    ]
    assert rows[-2]["details"]["peak_rss_kib"] == result["generator_peak_rss_kib"]
    invocation = json.loads((tmp_path / "generator-invocation.json").read_bytes())
    bounds = invocation["target_roundtrips"]["start"]["target_minus_controller_monotonic_bounds_ns"]
    assert bounds[0] <= 0 <= bounds[1]
    wall = invocation["target_roundtrips"]["start"]["target_minus_controller_utc_bounds_ns"]
    assert wall[0] <= 0 <= wall[1]
    assert invocation["start"]["monotonic_after_ns"] >= invocation["start"]["monotonic_ns"]


def test_generator_timeout_reaps_owned_child_and_retains_exit(tmp_path):
    log = tmp_path / "generator.log"
    phase_calls = []

    def sample(phase):
        phase_calls.append(phase)
        return {"cpu_seconds": 0.01, **clock_anchor()}

    target = SimpleNamespace(ready=lambda: None, sample=sample)
    with pytest.raises(subprocess.TimeoutExpired):
        peak.run_generator(
            target, [sys.executable, "-c", "import time; time.sleep(10)"], log, 0.2, (0,)
        )
    rows = events(tmp_path / "generator-resources.ndjson")
    assert [row["phase"] for row in rows if row["kind"] == "phase"][-2:] == ["exit", "shutdown"]
    assert rows[-2]["details"]["exit_code"] == -signal.SIGKILL
    assert (tmp_path / "generator-invocation.json").is_file()
    invocation = json.loads((tmp_path / "generator-invocation.json").read_bytes())
    assert invocation["end"] == rows[-2]["details"]["observed_exit"]
    assert phase_calls == ["measurement-start", "measurement-end"]


@pytest.mark.parametrize("interrupt", [False, True])
def test_target_launch_readiness_and_exit_are_recorded(tmp_path, monkeypatch, interrupt):
    context = tmp_path / "context"
    context.mkdir()
    fixtures = tmp_path / "fixtures"
    prepare_fixtures(fixtures)
    runtime = SimpleNamespace(
        adapter=SimpleNamespace(language="python"),
        launch_command=lambda *args, **kwargs: [
            sys.executable,
            "-c",
            "import time; time.sleep(10)",
        ],
    )
    target = Target(runtime, context, fixtures)
    monkeypatch.setattr(target, "wait_for_health", lambda _: time.monotonic_ns())
    monkeypatch.setattr("harness.lifecycle.check_process", lambda _: None)
    path = context / "target-resources.ndjson"
    expected = pytest.raises(KeyboardInterrupt) if interrupt else nullcontext()
    if interrupt:
        send_signal = os.killpg

        def interrupt_during_target_stop(pid, signum):
            send_signal(pid, signum)
            signal.raise_signal(signal.SIGINT)

        monkeypatch.setattr("harness.lifecycle.os.killpg", interrupt_during_target_stop)
    with expected, ResourceTimeline(path).recording() as timeline:
        target.resource_timeline = timeline
        with target.running():
            assert target.pid > 0
    assert target.process is None
    rows = events(path)
    assert [row["phase"] for row in rows] == [
        "baseline",
        "startup",
        "target-launch",
        "readiness",
        "target-exit",
        "shutdown",
    ]
    assert rows[3]["values"]["workload_process"]["cpu_seconds"] >= 0
    assert rows[4]["details"]["exit_code"] == -signal.SIGTERM
    assert rows[4]["details"]["peak_rss_kib"] > 0
    assert rows[4]["details"]["cpu_seconds"] >= 0


def test_native_drain_is_documented_separately_from_invocation(tmp_path):
    (tmp_path / "generator-invocation.json").write_text(
        json.dumps(
            {
                "start": {"monotonic_ns": 10},
                "end": {"monotonic_ns": 90},
            }
        )
    )
    peak.record_native_phase_markers(
        tmp_path, {"start_ns": 20, "cutoff_ns": 70, "drain_end_ns": 80}
    )
    phases = json.loads((tmp_path / "native-phases.json").read_bytes())
    assert phases["boundaries_within_controller_invocation"] is True
    assert (phases["workload_start_ns"], phases["drain_start_ns"], phases["drain_end_ns"]) == (
        20,
        70,
        80,
    )


def test_signal_after_sampler_start_stops_thread_before_archiving(tmp_path, monkeypatch):
    path = tmp_path / "resources.ndjson"
    timeline = ResourceTimeline(path)
    thread_type = resource_timeline.Thread

    class InterruptedStart(thread_type):
        def start(self):
            super().start()
            signal.raise_signal(signal.SIGTERM)

    monkeypatch.setattr(resource_timeline, "Thread", InterruptedStart)
    with (
        peak.benchmark_interrupts(),
        pytest.raises(peak.BenchmarkInterrupted),
        timeline.recording(),
    ):
        pytest.fail("The fixture must deliver the signal just after starting the sampler")
    assert timeline.stopped.is_set()
    assert [row["phase"] for row in events(path)] == ["baseline", "shutdown"]


def test_cgroup_samples_use_workload_membership(tmp_path, monkeypatch):
    proc = tmp_path / "proc"
    (proc / "self").mkdir(parents=True)
    (proc / "4321").mkdir()
    (proc / "self/cgroup").write_text("0::/controller\n")
    (proc / "4321/cgroup").write_text("0::/isolated\n")
    groups = tmp_path / "cgroups"
    (groups / "controller").mkdir(parents=True)
    (groups / "isolated").mkdir()
    (groups / "cgroup.controllers").write_text("cpu memory")
    (proc / "self/mountinfo").write_text(f"20 1 0:20 / {groups} rw - cgroup2 cgroup rw\n")
    monkeypatch.setattr(resource_timeline, "PROC", proc)
    host = resource_timeline.LinuxResources(tmp_path)
    host.mounts = mount_inventory(proc)
    assert host.cgroup(None) == ([groups / "controller", groups], None)
    assert host.cgroup(4321) == ([groups / "isolated", groups], None)


def test_target_zombie_is_reaped_without_losing_exit_evidence(tmp_path):
    path = tmp_path / "resources.ndjson"
    with ResourceTimeline(path).recording() as timeline:
        child = subprocess.Popen(
            [sys.executable, "-c", "raise SystemExit(7)"], start_new_session=True
        )
        process = ObservedChild(child, lambda usage: timeline.mark("target-exit", details=usage))
        try:
            os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)
            session = object.__new__(LocalTargetSession)
            session.target = SimpleNamespace(process=process, resource_timeline=timeline)
            with pytest.raises(
                ValueError, match="Adapter exited before resource sampling with code 7"
            ):
                session.sample("measurement-end")
        finally:
            process.wait(1)
    exit_ = events(path)[-2]
    assert exit_["phase"] == "target-exit"
    assert exit_["details"]["exit_code"] == 7
    assert exit_["details"]["peak_rss_kib"] > 0


def test_background_sampler_failure_is_retained_and_reaches_runner(tmp_path, monkeypatch):
    path = tmp_path / "resources.ndjson"
    timeline = ResourceTimeline(path, interval=0.01)
    collect = timeline.resources.snapshot

    def fail_periodic(*args):
        raise PermissionError("fixture periodic telemetry failure")

    def record_until_periodic_failure():
        with timeline.recording():
            monkeypatch.setattr(timeline.resources, "snapshot", fail_periodic)
            assert timeline.stopped.wait(1)
            monkeypatch.setattr(timeline.resources, "snapshot", collect)

    with pytest.raises(RuntimeError, match="fixture periodic telemetry failure"):
        record_until_periodic_failure()
    assert events(path)[-1]["details"]["sampler_failure"]["type"] == "PermissionError"


def test_failed_start_boundary_does_not_send_an_end_sample(tmp_path):
    calls = []

    def lost_sample(phase):
        calls.append(phase)
        raise TimeoutError("fixture start reply delayed")

    target = SimpleNamespace(ready=lambda: None, sample=lost_sample)
    with pytest.raises(TimeoutError, match="fixture start reply delayed"):
        peak.run_generator(target, ["unused"], tmp_path / "generator.log", 1, (0,))
    assert calls == ["measurement-start"]
    invocation = json.loads((tmp_path / "generator-invocation.json").read_bytes())
    assert invocation["target_roundtrips"]["start"]["unavailable"]["type"] == "TimeoutError"


@pytest.mark.parametrize("role", ["generator", "target"])
def test_launch_interrupt_records_owned_pid_before_reaping(tmp_path, monkeypatch, role):
    real_spawn = subprocess.Popen

    def stop_after_spawn(*args, **kwargs):
        child = real_spawn(*args, **kwargs)
        signal.raise_signal(signal.SIGINT)
        return child

    monkeypatch.setattr(subprocess, "Popen", stop_after_spawn)
    command = [sys.executable, "-c", "import time; time.sleep(10)"]
    if role == "generator":
        path = tmp_path / "generator-resources.ndjson"
        session = fake_target()
        with pytest.raises(KeyboardInterrupt):
            peak.run_generator(session, command, tmp_path / "generator.log", 3, (0,))
        launched, exit_phase = "measurement", "exit"
    else:
        fixtures = tmp_path / "fixtures"
        prepare_fixtures(fixtures)
        adapter = SimpleNamespace(
            adapter=SimpleNamespace(language="python"),
            launch_command=lambda *args, **kwargs: command,
        )
        target = Target(adapter, tmp_path, fixtures)
        path = tmp_path / "target-resources.ndjson"
        with pytest.raises(KeyboardInterrupt), ResourceTimeline(path).recording() as timeline:
            target.resource_timeline = timeline
            target.launch()
        assert target.process is None
        launched, exit_phase = "target-launch", "target-exit"

    rows = events(path)
    launch = next(row for row in rows if row["phase"] == launched)
    exited = next(row for row in rows if row["phase"] == exit_phase)
    assert launch["workload_pid"] == exited["details"]["pid"] > 0
    assert launch["clock"]["monotonic_ns"] < exited["details"]["observed_exit"]["monotonic_ns"]
