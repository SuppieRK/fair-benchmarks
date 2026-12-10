import json
import tarfile
from pathlib import Path

import pytest
from publication_fixture import (
    RATES,
    REVISION,
    RUN,
    SERVER,
    WINDOW,
    cycle_artifacts,
    packed,
    qualify_snapshot,
    unpack,
)

from harness import publish_results
from harness.continuous_demand import workload_settings
from harness.publication import build_snapshot, check_cycle
from harness.runtime import read_json, sha256_file, write_json
from harness.scoring import comparison_identity, snapshot_scores
from harness.verify import SCENARIOS

pytestmark = pytest.mark.usefixtures("synthetic_zrk_pins")


def publish_cycle(tmp_path, monkeypatch, *, run=RUN, **kwargs):
    cycle_artifacts(tmp_path, **kwargs)
    monkeypatch.setattr(publish_results, "measurement_revision", lambda revision: "b" * 64)
    monkeypatch.setattr(publish_results, "main_sequence", lambda revision: 5)
    release = tmp_path / "release"
    publish_results.prepare_release(
        tmp_path, release, run, read_json(Path("site/scoring.json")), REVISION, 2
    )
    return read_json(release / "snapshot.json")


def test_complete_cycle_publishes_all_workloads_and_one_control_per_workload(tmp_path, monkeypatch):
    snapshot = publish_cycle(tmp_path, monkeypatch)
    assert snapshot["schema"] == 2
    assert snapshot["main_sequence"] == 5
    assert snapshot["scoring"]["qualification"] is None
    assert snapshot["scores"] == {}
    for key in SCENARIOS:
        scenario = snapshot["scenarios"][key]
        assert set(scenario["anchor"]) == {"before"}
        assert scenario["anchor"]["before"]["status"] == "measured"
        result = scenario["adapters"][SERVER]
        assert result["median_goodput"] == RATES.get(key, 100)
        assert result["eligible_windows"]
        assert [
            window["launch"] for window in result["windows"] if "concurrency_probe" in window
        ] == [2, 5]
        assert result["qualification"]["probe_ratio"] == 1
        assert (
            result["launch_interval"]["low"]
            == result["launch_interval"]["high"]
            == RATES.get(key, 100)
        )


def test_cycle_qualification_uses_before_control_and_six_launch_scores(tmp_path, monkeypatch):
    snapshot = publish_cycle(tmp_path, monkeypatch)
    qualify_snapshot(snapshot)
    score = snapshot_scores(snapshot)[SERVER]
    assert score["bounds"] == pytest.approx([50.5, 50.5])
    assert score["displayed"] == 50.5
    snapshot["scenarios"]["webhook"]["anchor"]["before"]["goodput"] = 102
    assert snapshot_scores(snapshot) == {}


def test_continuous_cycle_certifies_one_window_per_launch(tmp_path, monkeypatch):
    def continuous(_, scenario, entries, prefix):
        entries[prefix + WINDOW]["client_load"] = {"qualified": scenario != "health"}

    snapshot = publish_cycle(tmp_path, monkeypatch, methodology=8, edit=continuous)
    assert snapshot["methodology_version"] == 8
    for scenario in SCENARIOS:
        result = snapshot["scenarios"][scenario]["adapters"][SERVER]
        assert [window["launch"] for window in result["windows"]] == list(range(1, 7))
        assert all("concurrency_probe" not in window for window in result["windows"])
        assert "probe_ratio" not in result["qualification"]
        assert not result["eligible_windows"]
    qualify_snapshot(snapshot)
    assert snapshot_scores(snapshot) == {}


@pytest.mark.parametrize(("methodology", "queued"), [(8, True), (8, False), (9, True), (10, True)])
def test_current_target_contract_replays_and_scores_a_continuous_cycle(
    tmp_path, monkeypatch, methodology, queued
):
    cohort = cycle_artifacts(
        tmp_path, contract=6, methodology=methodology, manifest=True, queued=queued
    )
    run = {
        **RUN,
        "target_contract_version": 6,
        "outcomes": {"measurement": "success", "cleanup": "success"},
    }
    monkeypatch.setattr(publish_results, "measurement_revision", lambda revision: "b" * 64)
    monkeypatch.setattr(publish_results, "main_sequence", lambda revision: 5)
    release = tmp_path / "release"
    publish_results.prepare_release(
        tmp_path, release, run, read_json(Path("site/scoring.json")), REVISION, 2
    )
    snapshot = read_json(release / "snapshot.json")
    qualify_snapshot(snapshot)
    snapshot["scoring"]["qualification"]["anchor_build"]["wheelhouse_sha256"] = snapshot["bundles"][
        "control"
    ]["wheelhouse_sha256"]
    score = snapshot_scores(snapshot).get(SERVER)
    assert (score["displayed"] if score else None) == (50.5 if queued else None)
    health = snapshot["scenarios"]["health"]["adapters"][SERVER]
    assert health["median_goodput"] == RATES.get("health", 100)
    assert health["qualification"]["target_pressure_windows"] == (6 if queued else 0)
    assert health["qualification"]["flags"] == ([] if queued else ["target_capacity_unconfirmed"])
    if methodology == 9:
        assert snapshot["cycle"]["socket_capacity"] == cohort["socket_capacity"]
        assert snapshot["cycle"]["phases"]["reference_before"] is not None
        cohort["load_profiles"]["health"]["concurrency"] = 64
        with pytest.raises(ValueError, match="measured reference route"):
            check_cycle(cohort, {})
        policy = snapshot["scoring"]
        comparison = comparison_identity(snapshot, policy)
        assert comparison
        health_settings = policy["qualification"]["load_profiles"]["health"]
        health_settings.pop("concurrency")
        assert comparison_identity(snapshot, policy) == comparison
        health_settings["demand_policy"] = "different"
        assert comparison_identity(snapshot, policy) is None


def test_cycle_can_publish_an_initial_reference_failure(tmp_path):
    cohort = cycle_artifacts(tmp_path / "source", contract=6, methodology=9, through=0)
    cohort.pop("socket_capacity")
    cohort.update(
        launches=[],
        prepared_builds={},
        load_profiles=workload_settings([0, 1]),
        reference_path={},
        failure={"type": "TimeoutError", "stage": "setup"},
    )
    saved = tmp_path / "cycle"
    saved.mkdir()
    write_json(saved / "cohort.json", cohort)
    release = tmp_path / "release"
    run = {**RUN, "target_contract_version": 6}
    build_snapshot(tmp_path, release, run, read_json(Path("site/scoring.json")), main_sequence=5)
    snapshot = read_json(release / "snapshot.json")
    assert snapshot["scores"] == {}
    assert snapshot["cycle"]["failure"] == cohort["failure"]
    assert snapshot["scenarios"]["health"]["adapters"][SERVER]["status"] == "missing"


@pytest.mark.parametrize("scenario", ["health", "webhook", "websocket"])
def test_publication_requires_warmed_connections_before_measurement(
    tmp_path, monkeypatch, scenario
):
    def edit(i, key, entries, prefix):
        if i != 2 or key != scenario:
            return
        window = prefix + "windows/measurement-1/"
        if scenario == "health":
            entries[window + "zrk.json"]["closed_window"].pop("connection_warmup")
        else:
            native = "measurement/" if scenario == "webhook" else ""
            entries.pop(window + native + "connection-warmup.tsv")

    snapshot = publish_cycle(
        tmp_path,
        monkeypatch,
        run={**RUN, "target_contract_version": 6},
        contract=6,
        methodology=10,
        edit=edit,
    )
    result = snapshot["scenarios"][scenario]["adapters"][SERVER]
    assert result["launches"][1]["window_failure"] == {
        "window": "measurement-1",
        "reason": "connection_warmup_missing",
    }
    qualify_snapshot(snapshot)
    snapshot["scoring"]["qualification"]["anchor_build"]["wheelhouse_sha256"] = snapshot["bundles"][
        "control"
    ]["wheelhouse_sha256"]
    assert snapshot_scores(snapshot) == {}


@pytest.mark.parametrize(
    ("probes", "flag"),
    [((114, 116), "target_not_saturated"), ((84, 86), None), ((80, 89), "throughput_regressed")],
)
def test_probe_bands_compare_mean_of_both_probes_with_six_baselines(
    tmp_path, monkeypatch, probes, flag
):
    snapshot = publish_cycle(tmp_path, monkeypatch, probes=probes)
    result = snapshot["scenarios"]["health"]["adapters"][SERVER]
    assert result["qualification"]["flags"] == ([flag] if flag else [])
    assert result["eligible_windows"] is (flag is None)
    assert result["median_goodput"] == 100
    qualify_snapshot(snapshot)
    assert bool(snapshot_scores(snapshot)) is (flag is None)


@pytest.mark.parametrize(
    ("flagged", "missing", "eligible"), [(2, False, True), (4, False, False), (1, True, False)]
)
def test_median_gates_retain_window_flags_and_require_complete_support(
    tmp_path, monkeypatch, flagged, missing, eligible
):
    def edit(i, key, entries, prefix):
        window = entries[prefix + WINDOW]
        if key == "health" and 1 <= i <= flagged:
            window["http_message_bytes"]["upload"] = 450 * 1024**2
            entries[prefix + "windows/measurement-1/zrk.json"]["closed_window"][
                "admitted_request_bytes"
            ] = 450 * 1024**2
            window["measurement_cpu_share_upper_bound"] = window["generator_busy"] = 0.95
            entries[prefix + "windows/measurement-1/zrk.json"]["closed_window"]["cpu_cutoff"][
                "process_ns"
            ] = 19_000_000_000
            window["target_after"] = {
                **window["target_after"],
                "host_cpu_ticks": {
                    **window["target_after"]["host_cpu_ticks"],
                    "cpu1": [91, 0, 0, 0, 0, 0, 0, 9],
                },
            }
            if missing:
                del window["measurement_cpu_share_upper_bound"]

    snapshot = publish_cycle(tmp_path, monkeypatch, edit=edit)
    result = snapshot["scenarios"]["health"]["adapters"][SERVER]
    assert result["eligible_windows"] is eligible
    if not missing:
        assert set(result["windows"][0]["capacity_flags"]) == {
            "network_limited",
            "generator_limited",
            "target_cpu_steal",
        }
        assert result["windows"][0]["verdict"] == "pass"
        assert result["qualification"]["median_generator_share"] == (0.95 if flagged == 4 else 0.1)
    qualify_snapshot(snapshot)
    assert bool(snapshot_scores(snapshot)) is eligible


@pytest.mark.parametrize(
    "change", ["status", "elapsed", "request", "response", "timestamps", "rss"]
)
def test_failed_readiness_evidence_cannot_score(tmp_path, monkeypatch, change):
    def edit(i, key, entries, prefix):
        if i != 1 or key != "health":
            return
        target = unpack(entries["remote-target.tar.gz"])
        record = json.loads(target["target/startup.ndjson"])
        if change == "status":
            record.setdefault("representative_response", {})["status"] = 503
        elif change == "elapsed":
            record["readiness_elapsed_ns"] = 0
        elif change == "request":
            record.setdefault("representative_request", {})["body_hex"] = "7b7d"
        elif change == "rss":
            record["resources"].update(rss_kib=32_768, peak_rss_kib=0)
        elif change == "response":
            record.setdefault("representative_response", {}).update(
                body_bytes=2, body_prefix_hex="7b7d"
            )
        else:
            record["ready_ns"] = 0
        target["target/startup.ndjson"] = record
        entries["remote-target.tar.gz"] = packed(target)

    monkeypatch.setitem(RUN, "target_contract_version", 4)
    snapshot = publish_cycle(tmp_path, monkeypatch, edit=edit, contract=4)
    assert not snapshot["scenarios"]["health"]["adapters"][SERVER]["eligible_windows"]
    qualify_snapshot(snapshot)
    assert not snapshot_scores(snapshot)
    assert snapshot["scenarios"]["health"]["adapters"][SERVER]["asset"]


def test_legacy_replay_derives_readiness_and_concurrency_from_original_records(
    tmp_path, monkeypatch
):
    def edit(i, key, entries, prefix):
        if i != 1:
            return
        if key == "health":
            target = unpack(entries["remote-target.tar.gz"])
            record = json.loads(target["target/startup.ndjson"])
            del record["representative_response"]["headers"]
            target["target/startup.ndjson"] = record
            entries["remote-target.tar.gz"] = packed(target)
        if key == "download":
            for name in ("warmup-1", "measurement-1"):
                del entries[prefix + f"windows/{name}/worker-1.drain.tsv"]
        if key in {"webhook", "websocket"}:
            for name in ("warmup-1", "measurement-1"):
                entries[prefix + f"windows/{name}/window.json"].pop("peak_pending")

    snapshot = publish_cycle(tmp_path, monkeypatch, edit=edit)
    qualify_snapshot(snapshot)
    assert snapshot_scores(snapshot)[SERVER]["displayed"] == 50.5


def test_successful_measurement_requires_every_checkpoint_before_restore(tmp_path, monkeypatch):
    cycle_artifacts(tmp_path, contract=4, manifest=True)
    checkpoint = tmp_path / "benchmark-cycle-2-launch-4"
    saved = checkpoint.rename(tmp_path / "saved")
    run = {
        **RUN,
        "target_contract_version": 4,
        "outcomes": {"measurement": "success", "cleanup": "failure"},
    }
    release = tmp_path / "release"
    monkeypatch.setattr(publish_results, "measurement_revision", lambda _: "b" * 64)
    monkeypatch.setattr(publish_results, "main_sequence", lambda _: 5)
    run["outcomes"].update(cycle_step="success", measurement="failure")
    with pytest.raises(ValueError, match="launch-4"):
        publish_results.prepare_release(tmp_path, release, run, None, REVISION, 2)
    assert not release.exists()
    saved.rename(checkpoint)
    publish_results.prepare_release(tmp_path, release, run, None, REVISION, 2)
    assert (
        len(
            read_json(release / "snapshot.json")["scenarios"]["health"]["adapters"][SERVER][
                "launches"
            ]
        )
        == 6
    )


def test_cycle_keeps_failed_or_missing_evidence_publishable(tmp_path, monkeypatch):
    snapshot = publish_cycle(tmp_path, monkeypatch, through=2)
    result = snapshot["scenarios"]["health"]["adapters"][SERVER]
    assert result["status"] == "incomplete_launches"
    assert result["qualification"]["flags"]
    assert snapshot["scores"] == {}


@pytest.mark.parametrize(("contract", "finished"), [(6, n) for n in range(8)] + [(5, 1)])
def test_disconnect_preserves_only_earlier_verified_launches(
    tmp_path, monkeypatch, contract, finished
):
    def disconnect(i, scenario, entries, prefix):
        if i != 2:
            return
        launch = entries["launch.json"]
        order = launch["order"]
        stage = order[finished] if finished < len(order) else "session"
        failure = {"type": "OSError", "stage": stage}
        launch.update(exit_code=1, failure=failure)
        entries.pop("remote-target.tar.gz", None)
        if finished == len(order):
            return  # All baselines and probes finished before the final archive transfer.
        launch["phases"]["probes"] = {}
        launch["phases"]["workloads"] = {
            k: v for k, v in launch["phases"]["workloads"].items() if k in order[: finished + 1]
        }
        windows = prefix + "windows/"
        completed = scenario in order[:finished]
        for path in list(entries):
            if path.startswith(windows):
                phase = path.removeprefix(windows).split("/")[0]
                keep = (
                    phase in ("warmup-1", "measurement-1")
                    if completed
                    else (scenario == stage and phase == "warmup-1")
                )
                if not keep:
                    del entries[path]
        if not completed:
            result = entries[prefix + "result.json"]
            result.update(
                status="execution_failed" if scenario == stage else "not_run",
                windows=[],
                median_goodput=None,
                warmups=result["warmups"] if scenario == stage else [],
                failure=failure if scenario == stage else None,
            )

    monkeypatch.setitem(RUN, "target_contract_version", contract)
    snapshot = publish_cycle(tmp_path, monkeypatch, through=2, contract=contract, edit=disconnect)
    assert set(snapshot["scenarios"]) == set(SCENARIOS)
    failed = snapshot["cycle"]["schedule"][2]
    stage = failed["order"][finished] if finished < len(SCENARIOS) else "session"
    assert failed["failure"] == {"type": "OSError", "stage": stage}
    assert failed["exit_code"] == 1
    for scenario in snapshot["scenarios"].values():
        result = scenario["adapters"][SERVER]
        assert [(w["launch"], w["verdict"]) for w in result["windows"]] == [(1, "pass")]
        assert scenario["anchor"]["before"]["status"] == "measured"
        assert result["launches"][1]["status"] == "target_evidence_missing"
        assert result["launches"][1]["median_goodput"] is None
        assert {sample["launch"] for sample in result["startup"]} == {1}
        assert result["launches"][1]["failure"] == failed["failure"]
        assert not result["eligible_windows"]
    assert snapshot["scores"] == {}


@pytest.mark.parametrize(
    ("case", "error", "reason"),
    [
        ("empty_member", ValueError, "invalid evidence file"),
        ("empty_tar", ValueError, "Empty target evidence archive"),
        ("truncated_footer", EOFError, "end-of-stream"),
        ("corrupt_tar", OSError, "gzip"),
        ("bad_deployment", ValueError, "audited bundle"),
        ("successful_launch", ValueError, "audited bundle"),
    ],
)
def test_missing_target_recovery_rejects_invalid_checkpoint(
    tmp_path, monkeypatch, case, error, reason
):
    def edit(i, key, entries, _prefix):
        if i != 2 or key != "health":
            return
        if case != "successful_launch":
            entries["launch.json"].update(
                exit_code=1, failure={"type": "OSError", "stage": "session"}
            )
        archive = entries.pop("remote-target.tar.gz")
        if case == "truncated_footer":
            entries["remote-target.tar.gz"] = archive[:-8]
        elif case == "bad_deployment":
            entries["remote-target.json"]["bundle_sha256"] = "0" * 64
        elif case == "empty_member":
            entries["remote-target.tar.gz"] = b""
        elif case == "empty_tar":
            entries["remote-target.tar.gz"] = packed({})
        elif case == "corrupt_tar":
            entries["remote-target.tar.gz"] = b"unreadable"

    monkeypatch.setitem(RUN, "target_contract_version", 6)
    with pytest.raises(error, match=reason):
        publish_cycle(tmp_path, monkeypatch, through=2, contract=6, edit=edit)


@pytest.mark.parametrize(
    "reason", ["wrong_process", "missing_postflight", "wrong_seed", "missing_phase"]
)
def test_cycle_requires_shared_serving_process_conformance_and_timestamps(
    tmp_path, monkeypatch, reason
):
    def edit(i, key, entries, prefix):
        if i != 5 or key != "webhook":
            return
        if reason == "wrong_process":
            entries[prefix + "windows/probe-1/window.json"]["target_before"]["pid"] += 10
        elif reason == "missing_phase":
            del entries[prefix + "windows/probe-1/phase.json"]
        else:
            target = unpack(entries["remote-target.tar.gz"])
            record = json.loads(target["target/cycle.json"])
            if reason == "wrong_seed":
                record["seeds"]["health"] = "0" * 31 + "a"
            else:
                record["phases"] = [p for p in record["phases"] if p["name"] != "postflight"]
            target["target/cycle.json"] = record
            entries["remote-target.tar.gz"] = packed(target)

    snapshot = publish_cycle(tmp_path, monkeypatch, edit=edit)
    result = snapshot["scenarios"]["webhook"]["adapters"][SERVER]
    assert not result["eligible_windows"]
    assert snapshot["scores"] == {}
    assert result["asset"]


@pytest.mark.parametrize(
    "change",
    [
        "zero",
        "too_short",
        "overlap",
        "outside_workload",
        "workload_order",
        "outside_launch",
        "target_order",
        "target_zero",
        "target_outside",
        "target_reversed",
        "target_overlap",
    ],
)
def test_inconsistent_phase_chronology_keeps_evidence_unranked(tmp_path, monkeypatch, change):
    def edit(i, key, entries, prefix):
        if i != 2 or key != "health":
            return
        phases = entries["launch.json"]["phases"]
        measurement = entries[prefix + "windows/measurement-1/phase.json"]
        if change in {"zero", "too_short"}:
            measurement["end"] = dict(measurement["start"])
            measurement["end"]["monotonic_ns"] += int(change == "too_short")
        elif change.startswith("target_") and change not in {"target_zero", "target_order"}:
            measured = entries[prefix + "windows/measurement-1/window.json"]
            if change == "target_outside":
                measured["target_after"]["monotonic_after_ns"] = 10**18
            elif change == "target_reversed":
                measured["target_before"]["resource_read_started_ns"] = 10**18
            else:
                measured["target_before"]["resource_read_started_ns"] = 1
        elif change == "overlap":
            measurement["start"] = entries[prefix + "windows/warmup-1/phase.json"]["start"].copy()
        elif change == "outside_workload":
            phases["workloads"][key]["end"] = measurement["start"].copy()
        elif change == "workload_order":
            order = entries["launch.json"]["order"]
            first, second = order[:2]
            spans = phases["workloads"]
            spans[first], spans[second] = spans[second], spans[first]
        elif change == "outside_launch":
            phases["session"]["start"]["monotonic_ns"] = 0
        else:
            target = unpack(entries["remote-target.tar.gz"])
            record = json.loads(target["target/cycle.json"])
            preflight = next(p for p in record["phases"] if p["name"] == "preflight")
            if change == "target_zero":
                preflight["finished_monotonic_ns"] = preflight["started_monotonic_ns"]
            else:
                preflight["started_monotonic_ns"] = 0
            target["target/cycle.json"] = record
            entries["remote-target.tar.gz"] = packed(target)

    snapshot = publish_cycle(tmp_path, monkeypatch, edit=edit)
    qualify_snapshot(snapshot)
    assert snapshot_scores(snapshot) == {}
    assert snapshot["scenarios"]["health"]["adapters"][SERVER]["asset"]


@pytest.mark.parametrize(
    ("scenario", "missing"),
    [
        ("catalog", "generator-build.json"),
        ("health", "windows/warmup-1/worker-1.window.tsv"),
        ("upload", "windows/measurement-1/zrk.json"),
        ("upload", "windows/measurement-1/files-on-disk.tsv"),
        ("catalog", "windows/probe-1/worker-1.receipts"),
        ("webhook", "generator.json"),
        ("webhook", "windows/probe-1/measurement/admitted.tsv"),
        ("websocket", "windows/warmup-probe-1/received.tsv"),
        ("json", "windows/measurement-1/generator-invocation.json"),
    ],
)
def test_ranking_requires_native_generator_evidence(tmp_path, monkeypatch, scenario, missing):
    def edit(i, key, entries, prefix):
        if i == 2 and key == scenario:
            entries.pop(prefix + missing, None)

    snapshot = publish_cycle(tmp_path, monkeypatch, edit=edit)
    result = snapshot["scenarios"][scenario]["adapters"][SERVER]
    assert result["asset"]
    assert not result["eligible_windows"]


@pytest.mark.parametrize(
    "change", ["zrk_count", "webhook_credit", "websocket_credit", "invocation", "changed_build"]
)
def test_native_counts_bounds_and_tool_build_must_match(tmp_path, monkeypatch, change):
    def edit(i, key, entries, prefix):
        if i != 2:
            return
        window = prefix + "windows/probe-1/"
        if change == "zrk_count" and key == "download":
            proof = window + "worker-1.window.tsv"
            entries[proof] = entries[proof].replace(b"measured\t0\t", b"measured\t0\t9")
        elif change == "changed_build" and key == "catalog":
            entries[prefix + "generator-build.json"]["binary_sha256"] = "9" * 64
        elif change == "invocation" and key == "webhook":
            end = entries[window + "generator-invocation.json"]["end"]
            end["monotonic_ns"] -= 1
        elif change == "webhook_credit" and key == "webhook":
            proof = window + "measurement/received.tsv"
            rows = entries[proof].splitlines(keepends=True)
            fields = rows[0].split(b"\t")
            fields[4] = str(entries[window + "window.json"]["window"]["cutoff_ns"]).encode()
            rows[0] = b"\t".join(fields)
            entries[proof] = b"".join(rows)
        elif change == "websocket_credit" and key == "websocket":
            proof = window + "received.tsv"
            entries[proof] = entries[proof].replace(b"a\t", b"publisher\t", 1)

    snapshot = publish_cycle(tmp_path, monkeypatch, edit=edit)
    qualify_snapshot(snapshot)
    assert snapshot_scores(snapshot) == {}


def test_controller_cannot_record_reference_after_during_last_launch(tmp_path):
    cohort = cycle_artifacts(tmp_path)
    final = tmp_path / "benchmark-cycle-2-launch-6/cohort.json"
    cohort["phases"]["reference_after"] = cohort["phases"]["launch-6"]
    write_json(final, cohort)
    publish_results.restore_checkpoints(tmp_path, 2)
    release = tmp_path / "release"
    build_snapshot(tmp_path, release, RUN, read_json(Path("site/scoring.json")), main_sequence=5)
    snapshot = read_json(release / "snapshot.json")
    qualify_snapshot(snapshot)
    assert snapshot_scores(snapshot) == {}
    assert snapshot["cycle"]["phases"]["reference_after"] is None


def test_cycle_requires_the_default_fixture_rate_when_the_cohort_omits_it(tmp_path, monkeypatch):
    def edit(i, key, entries, prefix):
        if i == 2 and key == "health":
            entries[prefix + "profile.json"]["fixture_rate"] = 2

    with pytest.raises(ValueError, match="load or seed"):
        publish_cycle(tmp_path, monkeypatch, edit=edit)


def test_manifest_without_any_launch_reports_missing_attempt(tmp_path, monkeypatch):
    cohort = cycle_artifacts(tmp_path / "source", through=0)
    manifest = tmp_path / "benchmark-cycle-2-manifest"
    manifest.mkdir()
    cohort.update(launches=[], prepared_builds={}, reference_path={})
    write_json(manifest / "cohort.json", cohort)
    monkeypatch.setattr(
        publish_results, "measurement_revision", lambda revision: cohort["harness_revision"]
    )
    monkeypatch.setattr(publish_results, "main_sequence", lambda revision: 5)
    publish_results.prepare_release(
        tmp_path, tmp_path / "release", RUN, read_json(Path("site/scoring.json")), REVISION, 2
    )
    snapshot = read_json(tmp_path / "release/snapshot.json")
    assert snapshot["server"]["version"] is None
    assert snapshot["scores"] == {}
    assert all(
        row["adapters"][SERVER]["status"] == "missing" for row in snapshot["scenarios"].values()
    )


def test_consistent_launch_and_manifest_must_match_seeded_order(tmp_path):
    cohort = cycle_artifacts(tmp_path, through=0)
    directory = tmp_path / "benchmark-cycle-2-control"
    cohort["order_seed"] = "0" * 32
    write_json(directory / "cohort.json", cohort)
    archive = directory / "control/evidence.tar.gz"
    contents = unpack(archive.read_bytes())
    launch = json.loads(contents["launch.json"])
    launch["order_seed"] = cohort["order_seed"]
    contents["launch.json"] = launch
    archive.write_bytes(packed(contents))
    archive.with_suffix(".gz.sha256").write_text(f"{sha256_file(archive)}  evidence.tar.gz\n")
    publish_results.restore_checkpoints(tmp_path, 2)
    with pytest.raises(ValueError, match="launch schedule"):
        build_snapshot(tmp_path, tmp_path / "release", RUN, main_sequence=5)


def test_snapshot_rejects_mixed_cycle_and_scenario_evidence(tmp_path):
    cycle_artifacts(tmp_path, through=0)
    publish_results.restore_checkpoints(tmp_path, 2)
    (tmp_path / "benchmark-health-2").mkdir()

    with pytest.raises(ValueError, match="Mixed scenario and cycle evidence"):
        build_snapshot(tmp_path, tmp_path / "release", RUN)


def test_cycle_rejects_a_workload_host_from_another_boot(tmp_path, monkeypatch):
    def edit(i, key, entries, prefix):
        if key == "health":
            path = prefix + "generator-host.json"
            entries[path] = {**entries[path], "boot_id_sha256": "f" * 64}

    with pytest.raises(ValueError, match="recorded generator inventory"):
        publish_cycle(tmp_path, monkeypatch, through=0, edit=edit)


def test_corrupt_cycle_checksum_stops_publication(tmp_path):
    cycle_artifacts(tmp_path, through=0)
    archive = tmp_path / "benchmark-cycle-2-control/control/evidence.tar.gz"
    archive.write_bytes(archive.read_bytes() + b"corrupt")
    publish_results.restore_checkpoints(tmp_path, 2)

    with pytest.raises(ValueError, match="checksum mismatch"):
        build_snapshot(tmp_path, tmp_path / "release", RUN, main_sequence=5)


def test_cycle_start_failure_before_target_connection_keeps_every_not_run_workload(
    tmp_path, monkeypatch
):
    def edit(i, key, entries, prefix):
        entries.pop("remote-target.tar.gz", None)
        entries.pop("remote-target.json", None)
        entries[prefix + "result.json"] = {
            "status": "not_run",
            "windows": [],
            "warmups": [],
            "median_goodput": None,
            "failure": None,
        }
        entries["launch.json"].update(exit_code=1, failure={"type": "OSError", "stage": "session"})

    snapshot = publish_cycle(tmp_path, monkeypatch, edit=edit, through=0)
    assert snapshot["scores"] == {}
    for scenario in snapshot["scenarios"].values():
        before = scenario["anchor"]["before"]
        assert before["status"] in {"failed", "not_run", "target_mismatch"}
        with tarfile.open(tmp_path / "release" / before["asset"]) as asset:
            assert json.load(asset.extractfile("measurement.json"))["failure"] == {
                "type": "OSError",
                "stage": "session",
            }


@pytest.mark.parametrize("reason", ["cpu", "verification_thread", "probe_warmup"])
def test_cycle_rejects_incomplete_http_and_warmup_support(tmp_path, monkeypatch, reason):
    def edit(i, key, entries, prefix):
        if i != 2 or key != "health":
            return
        if reason == "probe_warmup":
            del entries[prefix + "windows/warmup-probe-1/window.json"]["goodput_count"]
        elif reason == "cpu":
            del entries[prefix + WINDOW]["measurement_cpu_share_upper_bound"]
        else:
            del entries[prefix + WINDOW]["verification_thread_share"]

    snapshot = publish_cycle(tmp_path, monkeypatch, edit=edit)
    assert not snapshot["scenarios"]["health"]["adapters"][SERVER]["eligible_windows"]


def test_measured_revision_cannot_downgrade_to_legacy_evidence(tmp_path):
    cycle_artifacts(tmp_path, through=0)
    publish_results.restore_checkpoints(tmp_path, 2)
    with pytest.raises(ValueError, match="target contract"):
        build_snapshot(tmp_path, tmp_path / "release", {**RUN, "target_contract_version": 3})


def test_release_retains_exact_candidate_and_control_packages(tmp_path):
    cycle_artifacts(tmp_path, bundles=True, through=1)
    publish_results.restore_checkpoints(tmp_path, 2)
    release = tmp_path / "release"
    build_snapshot(tmp_path, release, {**RUN, "target_contract_version": 3}, main_sequence=5)
    snapshot = read_json(release / "snapshot.json")
    for role, record in snapshot["bundles"].items():
        original = tmp_path / "benchmark-bundles-2" / f"{role}.tar.gz"
        assert (release / record["asset"]).read_bytes() == original.read_bytes()
        assert record["sha256"] == sha256_file(original)
        assert record["bytes"] == original.stat().st_size
    assert set(snapshot["bundles"]) == {"candidate", "control"}
    anchor = snapshot["scenarios"]["health"]["anchor"]["before"]
    assert anchor["wheelhouse_sha256"] == snapshot["bundles"]["control"]["wheelhouse_sha256"]
    assert anchor["bundle_sha256"] == snapshot["bundles"]["control"]["sha256"]


@pytest.mark.parametrize("change", ["target", "deployment", "wheelhouse", "swapped", "missing"])
def test_measured_launch_must_identify_the_exact_published_bundle(tmp_path, change):
    def edit(i, key, entries, prefix):
        if i or key != "health":
            return
        if change == "deployment":
            entries["remote-target.json"]["bundle_sha256"] = "0" * 64
        if change in {"target", "wheelhouse"}:
            target = unpack(entries["remote-target.tar.gz"])
            name, field = (
                ("bundle.json", "wheelhouse_sha256")
                if change == "wheelhouse"
                else ("target/cycle.json", "bundle_sha256")
            )
            target[name] = {**json.loads(target[name]), field: "0" * 64}
            entries["remote-target.tar.gz"] = packed(target)

    cycle_artifacts(tmp_path, bundles=True, through=0, edit=edit)
    directory = tmp_path / "benchmark-bundles-2"
    if change == "swapped":
        (directory / "candidate.tar.gz").write_bytes((directory / "control.tar.gz").read_bytes())
    if change == "missing":
        (directory / "candidate.tar.gz").unlink()
    publish_results.restore_checkpoints(tmp_path, 2)
    with pytest.raises(ValueError, match="bundle|package"):
        build_snapshot(tmp_path, tmp_path / "release", {**RUN, "target_contract_version": 3})


@pytest.mark.parametrize("role", [0, 1])
def test_launch_manifests_must_match_files_in_downloadable_package(tmp_path, role):
    def edit(i, scenario, entries, prefix):
        if i == role and scenario == "health":
            target = unpack(entries["remote-target.tar.gz"])
            target["runtime-artifacts.txt"] = b"unrelated manifest"
            entries["remote-target.tar.gz"] = packed(target)

    cycle_artifacts(tmp_path, contract=6, edit=edit)
    publish_results.restore_checkpoints(tmp_path, 2)
    with pytest.raises(ValueError, match="audited bundle"):
        build_snapshot(tmp_path, tmp_path / "release", RUN)


def test_qualified_v3_measurement_is_independent_of_cleanup(tmp_path):
    cycle_artifacts(tmp_path, bundles=True)
    publish_results.restore_checkpoints(tmp_path, 2)
    release = tmp_path / "release"
    outcomes = {"measurement": "success", "cleanup": "failure"}
    build_snapshot(
        tmp_path,
        release,
        {**RUN, "target_contract_version": 3, "outcomes": outcomes},
        read_json(Path("site/scoring.json")),
        main_sequence=5,
    )
    snapshot = read_json(release / "snapshot.json")
    qualify_snapshot(snapshot)
    webhook = snapshot["scenarios"]["webhook"]["adapters"][SERVER]
    assert webhook["windows"][0]["generator_invocation_busy"] == 0.1
    assert webhook["windows"][0]["generator_busy"] == pytest.approx(0.05)
    snapshot["conclusion"] = "failure"
    qualification = snapshot["scoring"]["qualification"]
    assert snapshot_scores(snapshot) == {}
    qualification["anchor_build"]["wheelhouse_sha256"] = snapshot["bundles"]["control"][
        "wheelhouse_sha256"
    ]
    assert snapshot_scores(snapshot)[SERVER]["displayed"] == 50.5
    for cleanup in ("cancelled", "timed_out"):
        snapshot["conclusion"] = cleanup
        snapshot["outcomes"]["cleanup"] = cleanup
        assert snapshot_scores(snapshot)[SERVER]["displayed"] == 50.5
    snapshot["outcomes"]["measurement"] = "failure"
    assert snapshot_scores(snapshot) == {}


def test_release_confirms_the_jdk_archive_used_in_this_attempt(tmp_path):
    def edit(i, key, entries, prefix):
        if i == 1 and key == "health":
            target = unpack(entries["remote-target.tar.gz"])
            target["runtime-jdk.json"] = {
                **json.loads(target["runtime-jdk.json"]),
                "archive_sha256": "0" * 64,
            }
            entries["remote-target.tar.gz"] = packed(target)

    cycle_artifacts(tmp_path, bundles=True, through=1, edit=edit)
    publish_results.restore_checkpoints(tmp_path, 2)
    with pytest.raises(ValueError, match="JDK"):
        build_snapshot(tmp_path, tmp_path / "release", {**RUN, "target_contract_version": 3})


def test_v3_probe_warmup_cannot_overlap_primary_measurements(tmp_path):
    def edit(i, key, entries, prefix):
        if i == 2 and key == "health":
            entries[prefix + "windows/warmup-probe-1/phase.json"] = entries[
                prefix + "windows/measurement-1/phase.json"
            ]

    cycle_artifacts(tmp_path, bundles=True, edit=edit)
    publish_results.restore_checkpoints(tmp_path, 2)
    build_snapshot(tmp_path, tmp_path / "release", {**RUN, "target_contract_version": 3})
    result = read_json(tmp_path / "release/snapshot.json")["scenarios"]["health"]["adapters"][
        SERVER
    ]
    assert not result["eligible_windows"]


@pytest.mark.parametrize(
    ("scenario", "native"),
    [
        ("catalog", "worker-1.receipts"),
        ("upload", "files-on-disk.tsv"),
        ("webhook", "measurement/received.tsv"),
        ("websocket", "received.tsv"),
    ],
)
def test_native_receipt_contents_must_agree_with_score(tmp_path, monkeypatch, scenario, native):
    def edit(i, key, entries, prefix):
        if i != 2 or key != scenario:
            return
        path = prefix + "windows/probe-1/" + native
        raw = entries[path]
        if scenario == "catalog":
            first, rest = raw.split(b"\0", 1)
            entries[path] = first.rsplit(b"\t", 1)[0] + b"\t{}\0" + rest
        else:
            rows = raw.splitlines(keepends=True)
            if scenario == "upload":
                rows[1] = rows[0]
            else:
                fields = rows[0].rstrip(b"\n").split(b"\t")
                fields[2] = b"e30="
                rows[0] = b"\t".join(fields) + b"\n"
            entries[path] = b"".join(rows)

    snapshot = publish_cycle(tmp_path, monkeypatch, edit=edit)
    qualify_snapshot(snapshot)
    assert not snapshot_scores(snapshot)


@pytest.mark.parametrize("observed", [None, "2,1,1,1,0", "1,1,2,1,0", "1,1,1,1,1"])
def test_webhook_credit_requires_single_valid_response_headers(tmp_path, observed):
    def edit(i, key, entries, prefix):
        if i != 1 or key != "webhook":
            return
        path = prefix + "windows/measurement-1/measurement/received.tsv"
        rows = entries[path].splitlines()
        first = rows[0].split(b"\t")[:7]
        assert first[-1] == b"true"
        if observed is not None:
            first.append(observed.encode())
        rows[0] = b"\t".join(first)
        entries[path] = b"\n".join(rows) + b"\n"

    cycle_artifacts(tmp_path, contract=4, edit=edit)
    publish_results.restore_checkpoints(tmp_path, 2)
    build_snapshot(tmp_path, tmp_path / "release", {**RUN, "target_contract_version": 4})
    run = read_json(tmp_path / "release/snapshot.json")
    assert not run["scenarios"]["webhook"]["adapters"][SERVER]["eligible_windows"]


def test_qualification_rejects_limited_doubled_probe(tmp_path, monkeypatch):
    def edit(i, key, entries, prefix):
        if i == 2 and key == "health":
            probe = prefix + "windows/probe-1/"
            window = entries[probe + "window.json"]
            window["measurement_cpu_share_upper_bound"] = window["generator_busy"] = 0.99
            entries[probe + "zrk.json"]["closed_window"]["cpu_cutoff"]["process_ns"] = (
                19_800_000_000
            )

    snapshot = publish_cycle(tmp_path, monkeypatch, edit=edit)
    qualify_snapshot(snapshot)
    decision = snapshot["scenarios"]["health"]["adapters"][SERVER]["qualification"]
    assert decision["probe_ratio"] is None
    assert "concurrency_probe_inconclusive" in decision["flags"]
    assert snapshot_scores(snapshot) == {}


def test_rank_requires_the_qualified_seeds_and_exclusions(tmp_path, monkeypatch):
    from harness.scoring import comparison_identity

    snapshot = publish_cycle(tmp_path, monkeypatch)
    qualify_snapshot(snapshot)
    policy = snapshot["scoring"]
    original = comparison_identity(snapshot, policy)
    assert original
    policy["exclusions"]["health"] = ["java/one", "java/two"]
    changed = comparison_identity(snapshot, policy)
    assert changed != original
    policy["exclusions"]["health"].reverse()
    assert comparison_identity(snapshot, policy) == changed
    snapshot["scenarios"]["catalog"]["seed"] = "e" * 32
    assert comparison_identity(snapshot, policy) is None


@pytest.mark.parametrize("change", ["lua_cpu", "process_cpu", "watchdog", "input_exhausted"])
def test_probe_must_match_native_zrk_capacity_evidence(tmp_path, monkeypatch, change):
    def edit(i, key, entries, prefix):
        if i not in (2, 5) or key != "health":
            return
        transport = entries[prefix + "windows/probe-1/zrk.json"]["closed_window"]
        if change == "lua_cpu":
            transport["measured_max_lua_worker_ns"] = 9_900_000_000
        elif change == "process_cpu":
            transport["cpu_cutoff"] = {
                "monotonic_ns": transport["cutoff_ns"],
                "process_ns": 19_800_000_000,
            }
        elif change == "watchdog":
            transport["watchdog_unavailable"] = 1
        else:
            transport["input_exhausted_connections"] = 1

    snapshot = publish_cycle(tmp_path, monkeypatch, edit=edit)
    qualify_snapshot(snapshot)
    assert not snapshot_scores(snapshot)


def test_bundled_probe_requires_headroom_during_native_traffic(tmp_path):
    def edit(i, key, entries, prefix):
        if i not in (2, 5) or key != "webhook":
            return
        probe = prefix + "windows/probe-1/"
        readings = [
            json.loads(row) for row in entries[probe + "generator-resources.ndjson"].splitlines()
        ]
        for point in readings:
            point["values"]["workload_process"]["cpu_seconds"] = (
                point["clock"]["monotonic_ns"] * 2 / 1e9
            )
        entries[probe + "generator-resources.ndjson"] = b"".join(
            json.dumps(point).encode() + b"\n" for point in readings
        )

    cycle_artifacts(tmp_path, bundles=True, edit=edit)
    publish_results.restore_checkpoints(tmp_path, 2)
    release = tmp_path / "release"
    build_snapshot(
        tmp_path,
        release,
        {
            **RUN,
            "target_contract_version": 3,
            "outcomes": {"measurement": "success", "cleanup": "success"},
        },
        read_json(Path("site/scoring.json")),
        main_sequence=5,
    )
    snapshot = read_json(release / "snapshot.json")
    result = snapshot["scenarios"]["webhook"]["adapters"][SERVER]
    for window in (result["windows"][1], result["windows"][4]):
        probe = window["concurrency_probe"]
        assert probe["generator_busy"] == 1
        assert probe["generator_invocation_busy"] == 0.1
    assert result["qualification"]["flags"] == ["concurrency_probe_inconclusive"]
    qualify_snapshot(snapshot)
    snapshot["scoring"]["qualification"]["anchor_build"]["wheelhouse_sha256"] = snapshot["bundles"][
        "control"
    ]["wheelhouse_sha256"]
    assert snapshot_scores(snapshot) == {}


@pytest.mark.parametrize(
    ("indices", "valid"),
    [
        ([1, 2, 3, 4], True),
        ([0, 1, 3, 3], False),
        ([0, 1, 3, 9], False),
        ([0, 1, 3, 100], False),
        ([1, 2, 4, 5], False),
    ],
)
def test_webhook_replay_allows_only_possible_admissions_at_cutoff(indices, valid):
    from harness.receipt_replay import valid_admissions

    generated = [f"event-{i}" for i in range(10)]
    observed = [f"event-{i}" for i in indices]
    assert valid_admissions(observed, generated, clients=2, webhook=True) is valid


@pytest.mark.parametrize(
    ("scenario", "change"),
    [
        ("health", "drain"),
        ("download", "missing_drain"),
        ("json", "histogram"),
        ("catalog", "p95"),
        ("upload", "p95"),
    ],
)
def test_native_http_drain_and_latency_must_match(tmp_path, monkeypatch, scenario, change):
    def edit(i, key, entries, prefix):
        if i != 2 or key != scenario:
            return
        window = prefix + "windows/probe-1/"
        worker = window + "worker-1.window.tsv"
        if change == "p95":
            entries[window + "window.json"]["p95_ms"] = 5000
        elif change == "drain":
            entries[worker] = entries[worker].replace(b"drain\t0\t0\t0", b"drain\t0\t0\t1")
        elif change == "missing_drain":
            entries[worker] = entries[worker].split(b"drain")[0]
        else:
            entries[worker] = entries[worker].replace(b"1=", b"100=")

    snapshot = publish_cycle(tmp_path, monkeypatch, edit=edit)
    qualify_snapshot(snapshot)
    assert not snapshot_scores(snapshot)


@pytest.mark.parametrize(("launch", "status"), [(0, "unavailable"), (1, "failed"), (1, None)])
def test_v4_audit_failure_remains_inspectable_and_unranked(tmp_path, launch, status):
    def edit(i, key, entries, prefix):
        if i == launch and key == "health":
            target = unpack(entries["remote-target.tar.gz"])
            record = json.loads(target["target/cycle.json"])
            phase = next(p for p in record["phases"] if p["name"] == "download-audit")
            if status:
                phase["status"] = status
            else:
                record["phases"].remove(phase)
            target["target/cycle.json"] = record
            entries["remote-target.tar.gz"] = packed(target)

    cycle_artifacts(tmp_path, contract=4, edit=edit)
    publish_results.restore_checkpoints(tmp_path, 2)
    build_snapshot(tmp_path, tmp_path / "release", {**RUN, "target_contract_version": 4})
    run = read_json(tmp_path / "release/snapshot.json")
    assert set(run["bundles"]) == {"candidate", "control"}
    measured = run["scenarios"]["download"]
    if launch:
        assert not measured["adapters"][SERVER]["eligible_windows"]
    else:
        assert measured["anchor"]["before"]["status"] != "measured"


def test_v4_ranking_requires_target_isolation_on_each_launch(tmp_path):
    def edit(i, key, entries, prefix):
        if i == 2 and key == "health":
            target = unpack(entries["remote-target.tar.gz"])
            record = json.loads(target["target/cycle.json"])
            record.pop("isolation", None)
            target["target/cycle.json"] = record
            entries["remote-target.tar.gz"] = packed(target)

    cycle_artifacts(tmp_path, contract=4, edit=edit)
    publish_results.restore_checkpoints(tmp_path, 2)
    build_snapshot(tmp_path, tmp_path / "release", {**RUN, "target_contract_version": 4})
    run = read_json(tmp_path / "release/snapshot.json")
    launch = run["scenarios"]["health"]["adapters"][SERVER]["launches"][1]
    assert launch["phases"]["target"] is None


def test_verified_drain_response_does_not_change_scored_http_goodput_or_p95(tmp_path, monkeypatch):
    def edit(i, key, entries, prefix):
        if i != 2 or key != "health":
            return
        window = prefix + "windows/probe-1/"
        report = entries[window + "zrk.json"]["closed_window"]
        arm = entries[window + "window.json"]
        report["issued"] += 1
        report["issued_by_connection"][0] += 1
        report["outstanding_at_cutoff"] = 1
        report["drain"]["responses"] = 1
        arm["issued"] = report["issued"]
        arm["late_correct"] = 1
        arm["groups"]["drain"] = {
            "latency_samples": 1,
            "latency_histogram_us": [[20, 1]],
            "p95_ms": 0.02,
        }
        worker = window + "worker-1.window.tsv"
        entries[worker] = entries[worker].replace(
            b"drain\t0\t0\t0\t0\t0\t0\t\t", b"drain\t0\t1\t0\t0\t3\t3\t2=1\t"
        )

    snapshot = publish_cycle(tmp_path, monkeypatch, edit=edit)
    qualify_snapshot(snapshot)
    assert snapshot_scores(snapshot)[SERVER]["displayed"] == 50.5
    probe = snapshot["scenarios"]["health"]["adapters"][SERVER]["windows"][1]["concurrency_probe"]
    assert (probe["correct"], probe["late_correct"], probe["p95_ms"]) == (1000, 1, 0.01)


def test_consistent_zrk_substitution_cannot_qualify(tmp_path, monkeypatch):
    def edit(i, key, entries, prefix):
        if key not in ("webhook", "websocket"):
            entries[prefix + "generator-build.json"]["binary_sha256"] = "9" * 64

    snapshot = publish_cycle(tmp_path, monkeypatch, edit=edit)
    qualify_snapshot(snapshot)
    assert not snapshot["scenarios"]["health"]["adapters"][SERVER]["eligible_windows"]
    assert snapshot_scores(snapshot) == {}


@pytest.mark.parametrize("ppm", [-40, 40])
def test_clock_rate_drift_can_qualify_but_mismatched_reference_kernel_cannot(
    tmp_path, monkeypatch, ppm
):
    def edit(i, key, entries, prefix):
        if i != 1 or key != "health":
            return
        invocation = entries[prefix + "windows/measurement-1/generator-invocation.json"]
        for edge in ("start", "end"):
            t = invocation[edge]["monotonic_ns"]
            offset = ppm * (t - invocation["start"]["monotonic_ns"]) // 1_000_000
            invocation["target_roundtrips"][edge] = {
                "controller_before": {"monotonic_ns": t},
                "controller_after": {"monotonic_ns": t},
                "target_monotonic_ns": t + offset,
                "target_monotonic_after_ns": t + offset,
                "target_minus_controller_monotonic_bounds_ns": [offset, offset],
            }

    monkeypatch.setitem(RUN, "outcomes", {"measurement": "success", "cleanup": "success"})
    monkeypatch.setitem(RUN, "target_contract_version", 4)
    snapshot = publish_cycle(tmp_path, monkeypatch, contract=4, edit=edit, manifest=True)
    qualify_snapshot(snapshot)
    snapshot["scoring"]["qualification"]["anchor_build"]["wheelhouse_sha256"] = snapshot["bundles"][
        "control"
    ]["wheelhouse_sha256"]
    assert snapshot_scores(snapshot)
    for scenario in snapshot["scenarios"].values():
        for phase in scenario["reference_path"].values():
            phase["target_environment"]["kernel"] = "different-kernel"
    assert snapshot_scores(snapshot) == {}


@pytest.mark.parametrize(
    "defect",
    [
        "same_boot",
        "malformed_generator_boot",
        "startup_cpu",
        "reference_span",
        "overlapping_transfers",
        "missing_reference",
        "malformed_transfer",
        "unexpected_reference",
    ],
)
def test_contract_six_physical_evidence_is_required_for_ranking(tmp_path, monkeypatch, defect):
    def edit(_i, key, entries, _prefix):
        if defect == "malformed_generator_boot":
            # The launch, workload, and cohort inventories share this runner reading.
            entries["generator-host.json"]["boot_id_sha256"] = "unavailable"
            return
        if key != "health" or defect not in {"same_boot", "startup_cpu"}:
            return
        target = unpack(entries["remote-target.tar.gz"])
        if defect == "same_boot":
            host = json.loads(target["target/host.json"])
            host["boot_id_sha256"] = entries["generator-host.json"]["boot_id_sha256"]
            target["target/host.json"] = host
        else:
            startup = json.loads(target["target/startup.ndjson"])
            startup["resources"]["cpu_seconds"] = 120
            target["target/startup.ndjson"] = startup
        entries["remote-target.tar.gz"] = packed(target)

    monkeypatch.setitem(RUN, "target_contract_version", 6)
    monkeypatch.setitem(RUN, "outcomes", {"measurement": "success", "cleanup": "success"})
    cycle_artifacts(tmp_path, contract=6, manifest=True, edit=edit)
    reference_defects = {
        "reference_span",
        "overlapping_transfers",
        "missing_reference",
        "malformed_transfer",
    }
    if defect in reference_defects or defect == "unexpected_reference":
        for path in tmp_path.glob("benchmark-cycle-2-*/cohort.json"):
            cohort = read_json(path)
            if defect == "reference_span":
                phase = cohort["phases"]["reference_before"]
                phase["end"]["monotonic_ns"] = phase["start"]["monotonic_ns"] + 10**9
            elif defect == "overlapping_transfers":
                transfer = cohort["reference_path"]["before"]["transfer"]
                transfer["download"] = transfer["upload"].copy()
            elif defect == "missing_reference":
                del cohort["reference_path"]
            elif defect == "unexpected_reference":
                cohort["reference_path"]["extra"] = "malformed"
            else:
                cohort["reference_path"]["before"]["transfer"] = ["upload", "download"]
            write_json(path, cohort)
    publish_results.restore_checkpoints(tmp_path, 2)
    build_snapshot(
        tmp_path, tmp_path / "release", RUN, read_json(Path("site/scoring.json")), main_sequence=5
    )
    snapshot = read_json(tmp_path / "release/snapshot.json")
    qualify_snapshot(snapshot)
    snapshot["scoring"]["qualification"]["anchor_build"]["wheelhouse_sha256"] = snapshot["bundles"][
        "control"
    ]["wheelhouse_sha256"]
    assert snapshot_scores(snapshot) == {}
    if defect in reference_defects:
        assert snapshot["cycle"]["phases"]["reference_before"] is None
    elif defect == "malformed_generator_boot":
        launches = snapshot["scenarios"]["health"]["adapters"][SERVER]["launches"]
        assert all(launch["status"] == "generator_identity_missing" for launch in launches)


def test_jvm_window_must_match_independent_driver_build(tmp_path, monkeypatch):
    from publication_fixture import GATLING_SOURCES, JAVA_VERSION_OUTPUT

    from harness.publication import matches_jvm_build

    classes = {
        "bench/runner/RoomPeak.class": "a" * 64,
        "bench/runner/WebhookSimulation.class": "b" * 64,
    }
    build = {
        "java": JAVA_VERSION_OUTPUT,
        "sources": dict(GATLING_SOURCES),
        "classes": classes,
        "jars": [["one.jar", "c" * 64], ["two.jar", "d" * 64]],
    }

    def recorded(value):
        return {"generator.json": json.dumps({"build": value}).encode()}

    cohort = {"revision": REVISION, "target_contract_version": 6, "_driver_build": build}
    assert matches_jvm_build(recorded(build), cohort)
    for changed in (
        {**build, "jars": build["jars"][::-1]},
        {**build, "classes": {**classes, "helper.class": "e" * 64}},
    ):
        assert not matches_jvm_build(recorded(changed), cohort)
    assert not matches_jvm_build(recorded(build), {**cohort, "_driver_build": None})
