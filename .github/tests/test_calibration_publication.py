import json
from pathlib import Path

import pytest
from publication_fixture import RUN, SERVER, cycle_artifacts, packed, unpack

from harness.publication import build_snapshot
from harness.publish_results import restore_checkpoints
from harness.runtime import read_json, write_json

pytestmark = pytest.mark.usefixtures("synthetic_zrk_pins")


@pytest.mark.parametrize(
    "defect", ["overlap", "boot", "payload", "remote_cpu", "generator_warmup", "transfer_warmup"]
)
def test_publisher_requires_nonoverlapping_target_lifetimes_and_real_calibration(tmp_path, defect):
    def edit(number, scenario, entries, _prefix):
        if defect == "overlap" and number == 0 and scenario == "health":
            target = unpack(entries["remote-target.tar.gz"])
            cycle = json.loads(target["target/cycle.json"])
            shutdown = next(p for p in cycle["phases"] if p["name"] == "shutdown")
            shutdown["finished_monotonic_ns"] += 100 * 10**9
            target["target/cycle.json"] = cycle
            entries["remote-target.tar.gz"] = packed(target)

    cycle_artifacts(tmp_path, contract=6, through=1, edit=edit)
    for path in tmp_path.glob("benchmark-cycle-2-*/cohort.json"):
        cohort = read_json(path)
        ref = cohort["reference_path"]["before"]
        if defect == "boot":
            ref["target_boot_sha256"] = "8" * 64
        elif defect == "payload":
            ref["payload_stages"]["bulk"]["end_ns"] = ref["payload_stages"]["bulk"]["start_ns"] + 1
        elif defect == "remote_cpu":
            ref["target_request"]["end_ns"] = ref["target_request"]["start_ns"] + 1
        elif defect == "generator_warmup":
            del ref["generator_cpu_stages"]["1"]["warmup_ns"]
        elif defect == "transfer_warmup":
            ref["transfer"]["download"]["warmup_start_ns"] = ref["transfer"]["upload"]["start_ns"]
        write_json(path, cohort)
    restore_checkpoints(tmp_path, 2)
    release = tmp_path / "release"
    build_snapshot(
        tmp_path,
        release,
        {**RUN, "target_contract_version": 6},
        read_json(Path("site/scoring.json")),
        main_sequence=5,
    )
    run = read_json(release / "snapshot.json")
    if defect == "overlap":
        assert (
            run["scenarios"]["health"]["adapters"][SERVER]["launches"][0]["status"]
            == "target_lifetime_overlap"
        )
        assert run["cycle"]["phases"]["reference_before"]
    else:
        assert run["cycle"]["phases"]["reference_before"] is None
        assert run["cycle"]["phases"]["reference_after"]
