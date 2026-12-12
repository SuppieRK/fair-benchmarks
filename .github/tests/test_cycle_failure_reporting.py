import json
import shutil

import pytest
from publication_fixture import RUN, cycle_artifacts

from harness.publication import build_snapshot
from harness.publish_results import restore_checkpoints
from harness.runtime import read_json, write_json


@pytest.mark.usefixtures("synthetic_zrk_pins")
@pytest.mark.parametrize("retained", [True, False])
def test_cycle_exposes_only_the_public_failure_from_launch_four(tmp_path, retained):
    failure = {"stage": "session", "type": "TimeoutError", "message": "private diagnostic"}

    def edit(number, _key, entries, _prefix):
        if number == 4:
            entries["launch.json"].update(exit_code=1, failure=failure)

    cohort = cycle_artifacts(tmp_path, edit=edit, through=4)
    last = tmp_path / "benchmark-cycle-2-launch-4"
    cohort["launches"][-1]["exit_code"] = 1
    if not retained:
        cohort["launches"][-1]["failure"] = failure
        shutil.rmtree(last / "launch-4")
    write_json(last / "cohort.json", cohort)
    restore_checkpoints(tmp_path, 2)
    build_snapshot(
        tmp_path, tmp_path / "release", {**RUN, "target_contract_version": 6}, main_sequence=5
    )
    snapshot = read_json(tmp_path / "release/snapshot.json")
    record = snapshot["cycle"]["schedule"][-1]
    assert record["launch"] == 4
    assert record["failure"] == {"type": "TimeoutError", "stage": "session"}
    assert "private diagnostic" not in json.dumps(snapshot)
