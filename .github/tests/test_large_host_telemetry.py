import io
import json
from copy import deepcopy

import pytest

from harness.publication import native_cpu_ticks, read_evidence_document
from harness.resource_timeline import JournalCpuTicks
from harness.snapshot_layout import compact_cycle_snapshot, expanded_cycle_snapshot


@pytest.mark.parametrize("cpus", [[3, 1535], list(range(1536))], ids=["pinned", "whole-host"])
def test_full_probe_journal_replays_the_allocated_cores(cpus):
    recorder = JournalCpuTicks(cpus)
    original = {
        f"cpu{cpu}": [10**9 + cpu, 200, 300, 10**10 + cpu, 20, 0, 0, cpu, 0, 0]
        for cpu in range(1536)
    }
    active = {
        key: [row[0] + 12345, *row[1:4], 19, 0, 0, row[7] + 7, 0, 0]
        for key, row in original.items()
    }

    def sample(ticks):
        return (
            json.dumps({"values": {"allocated_cpu_ticks": recorder.encode(ticks)}}).encode() + b"\n"
        )

    base = sample(original)
    measured = sample(active)
    # A probe launch samples its 215 seconds of scheduled traffic at 4 Hz.
    journal = base + measured * 860
    points = read_evidence_document(
        "target/target-resources.ndjson", len(journal), io.BytesIO(journal)
    )
    assert json.loads(base)["values"]["allocated_cpu_ticks"]["ids"] == cpus
    assert "ids" not in json.loads(measured)["values"]["allocated_cpu_ticks"]
    expected = {f"cpu{i}": tuple(active[f"cpu{i}"][:8]) for i in cpus}
    assert native_cpu_ticks(points[-1], points, cpus) == expected
    assert native_cpu_ticks(points[0], points, cpus)[f"cpu{cpus[-1]}"] == tuple(
        original[f"cpu{cpus[-1]}"][:8]
    )
    assert native_cpu_ticks(points[-1], points, [999]) is None


def test_seven_workloads_six_launches_fit_snapshot_limit_without_losing_hardware():
    cpus = list(range(1536))
    host = {
        "architecture": "aarch64",
        "cpu_ids": cpus,
        "cpu_models": {
            str(i): {"model": "large-cloud-host", "vendor": "example", "stepping": 2} for i in cpus
        },
    }
    runner = {"cpu_ids": [1, 3], "architecture": "x86_64"}
    reference = {
        key: {"target_cpu": {str(i): [20] * 5 for i in cpus}} for key in ["before", "after"]
    }
    launches = [{"launch": i, "target": host} for i in range(1, 7)]
    workload = {
        "generator_host": runner,
        "reference_path": reference,
        "adapters": {
            "java/example": {"target": host, "generator_host": runner, "launches": launches}
        },
    }
    # Independent records match JSON decoding; some workloads may use a different CPU set.
    snapshot = {
        "cycle": {"target_contract_version": 6},
        "scenarios": {
            k: deepcopy(workload)
            for k in ("health", "json", "upload", "download", "catalog", "webhook", "websocket")
        },
    }
    original = deepcopy(snapshot)
    assert len(json.dumps(snapshot, indent=2)) > 10 * 1024**2
    compact_cycle_snapshot(snapshot)
    encoded = json.dumps(snapshot, indent=2)
    assert len(encoded) < 10 * 1024**2
    assert expanded_cycle_snapshot(json.loads(encoded)) == original
    snapshot["scenarios"]["health"]["generator_host"] = -1
    with pytest.raises(ValueError, match="host reference"):
        expanded_cycle_snapshot(snapshot)


@pytest.mark.parametrize("change", ["duplicate", "columns", "ids", "null", "delta", "size", "text"])
def test_corrupt_compact_tick_columns_cannot_enter_evidence(change):
    recorder = JournalCpuTicks([3])
    ticks = {"cpu3": [19] * 8}
    base = recorder.encode(ticks)
    delta = recorder.encode(ticks)
    if change == "duplicate":
        delta = base
    elif change == "columns":
        base["base"] = [[19]]
    elif change == "ids":
        base["ids"] = [3, 3]
    elif change == "null":
        delta = None
    elif change == "delta":
        delta.pop("delta")
    else:
        delta["delta"][0] = "1 5" if change == "size" else "unexpected text"
    rows = [json.dumps({"values": {"allocated_cpu_ticks": row}}) for row in (base, delta)]
    raw = "\n".join(rows).encode()
    file = io.BytesIO(raw)
    with pytest.raises(ValueError, match="resource journal CPU"):
        read_evidence_document("target/target-resources.ndjson", len(raw), file)
