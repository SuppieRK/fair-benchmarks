from copy import deepcopy
from pathlib import Path

import pytest

from harness.runtime import read_json
from harness.scoring import comparison_identity, median_interval, snapshot_scores
from harness.verify import SCENARIOS


def qualified_snapshot():
    policy = read_json(Path("site/scoring.json"))
    policy["methodology_version"] = 6
    profile = {"seconds": 20, "warmup_seconds": 30}
    references = {
        "workloads": dict.fromkeys(SCENARIOS, 100),
        "startup": {
            "readiness_elapsed_ns": 200000000,
            "cpu_seconds": 0.1,
            "peak_rss_kib": 2048,
        },
    }
    policy["qualification"] = {
        "target_fingerprint": "dedicated-machine",
        "methodology_sha256": "a" * 64,
        "minimum_launches": 9,
        "load_profiles": dict.fromkeys(SCENARIOS, profile),
        "references": references,
    }
    result = {
        "eligible_windows": True,
        "median_goodput": 100,
        "launches": [{"median_goodput": 100, "goodput_range": [100, 100]}] * 9,
        "startup": [
            {
                "status": "ready",
                "resource_scope": "adapter PID and its threads",
                "attempt": 1,
                **references["startup"],
            }
        ]
        * 9,
    }
    return {
        "scoring": policy,
        "methodology_version": policy["methodology_version"],
        "methodology_sha256": "a" * 64,
        "target_fingerprint": "dedicated-machine",
        "scenarios": {
            key: {"load_profile": profile, "adapters": {"java/javalin": deepcopy(result)}}
            for key in SCENARIOS
        },
    }


def test_qualified_scores_are_frozen_from_the_policy_and_capture_bounds():
    run = qualified_snapshot()
    score = snapshot_scores(run)["java/javalin"]
    assert score["displayed"] == 50.5
    assert score["bounds"] == pytest.approx([50.5, 50.5])
    assert sum(part["contribution"] for part in score["startup"]) == pytest.approx(5.05)
    run["scoring"]["formula"]["span"] = 49
    assert snapshot_scores(run)["java/javalin"]["displayed"] == 25.5
    assert score["displayed"] == 50.5


@pytest.mark.parametrize(
    "reason", ["machine", "methodology", "load", "windows", "minimum", "interval", "startup"]
)
def test_withholds_scores_without_matched_qualification(reason):
    run = qualified_snapshot()
    health = run["scenarios"]["health"]
    result = health["adapters"]["java/javalin"]
    match reason:
        case "machine":
            run["target_fingerprint"] = "another-machine"
        case "methodology":
            run["methodology_sha256"] = "b" * 64
        case "load":
            health["load_profile"] = {}
        case "windows":
            result["eligible_windows"] = False
        case "minimum":
            result["launches"] = result["launches"][:2]
        case "interval":
            result["launches"] = result["launches"][:8]
            run["scoring"]["qualification"]["minimum_launches"] = 8
        case "startup":
            for attempt in result["startup"]:
                attempt["cpu_seconds"] = None
    assert snapshot_scores(run) == {}


def test_confidence_interval_treats_launches_as_independent_samples():
    assert median_interval([42] * 5) is None
    assert median_interval([1, 2, 3, 4, 5, 6]) == {"low": 1, "high": 6, "confidence": 0.95}
    assert median_interval(list(range(12))) == {"low": 2, "high": 9, "confidence": 0.95}
    assert median_interval([1] * 13, alpha=0.005, upper_values=[1] + [100] * 12) == {
        "low": 1,
        "high": 100,
        "confidence": 0.995,
    }


def test_reviewed_connector_is_rankable_under_the_current_policy_and_old_exclusions_stay_frozen():
    run = qualified_snapshot()
    for scenario in run["scenarios"].values():
        scenario["adapters"]["java/jooby"] = scenario["adapters"].pop("java/javalin")
    assert "java/jooby" in snapshot_scores(run)
    run["scoring"]["exclusions"] = {"websocket": ["java/jooby"]}
    assert snapshot_scores(run) == {}


def test_versioned_score_uses_same_harness_runner_and_path_bounds():
    run = qualified_snapshot()
    run.update(schema=2, harness_revision="f" * 64)
    qualification = run["scoring"]["qualification"]
    qualification.pop("target_fingerprint")
    qualification["target_capability"] = run["target_capability"] = "qualified VM plan and route"
    qualification["harness_revision"] = run["harness_revision"]
    capability = {"architecture": "x86_64", "cpu_capacity": 2, "label": "ubuntu-24.04"}
    qualification["runner_profiles"] = dict.fromkeys(SCENARIOS, capability)
    qualification["anchor_build"] = {
        "id": "python/aiohttp-control",
        "build_sha256": "a" * 64,
        "dependencies_sha256": "b" * 64,
    }
    qualification["anchor_goodput"] = dict.fromkeys(SCENARIOS, [80, 120])
    qualification["anchor_max_relative_drift"] = 0.1
    qualification["reference_duration_ns"] = {
        "small": [9, 11],
        "bulk": [19, 21],
        "target_cpu": [1, 3],
        "generator_cpu": [1, 3],
    }
    for key, result in run["scenarios"].items():
        result["load_profile"] = {**result["load_profile"], "load_cpus": [0, 2]}
        qualification["load_profiles"][key] = {"seconds": 20, "warmup_seconds": 30, "load_cores": 2}
        result["generator_host"] = {
            "architecture": "x86_64",
            "cpu_capacity": 2,
            "kernel": "updated",
            "cpu_models": {"0": "another CPU"},
            "runner": {
                "label": "ubuntu-24.04",
                "environment": "github-hosted",
                "image_version": "new",
            },
        }
        result["adapters"]["java/javalin"]["target"] = {"cpu_ids": [0, 2]}
        result["anchor"] = {
            phase: {**qualification["anchor_build"], "goodput": 100, "status": "measured"}
            for phase in ("before", "after")
        }
        result["reference_path"] = {
            phase: {
                "small": [10] * 5,
                "bulk": [20] * 5,
                "target_cpu": {"0": [2] * 5, "2": [2] * 5},
                "transfer": {
                    key: {"streams": 4, "verified_bytes": 2 * 1024**2, "elapsed_ns": 30_000_000_000}
                    for key in ("upload", "download")
                },
                "generator_cpu": [2] * 5,
            }
            for phase in ("before", "after")
        }
    assert snapshot_scores(run)["java/javalin"]["displayed"] == 50.5
    run["scenarios"]["health"]["reference_path"]["after"]["bulk"][0] = 22
    board = comparison_identity(run, run["scoring"])
    assert board
    run["target_fingerprint"] = "replacement kernel and CPU"
    assert comparison_identity(run, run["scoring"]) == board
    assert snapshot_scores(run)["java/javalin"]["displayed"] == 50.5
    run["target_capability"] = "different plan"
    assert comparison_identity(run, run["scoring"]) is None
    assert snapshot_scores(run) == {}
    qualification["target_capability"] = run["target_capability"]
    assert comparison_identity(run, run["scoring"]) not in (None, board)
    run["target_capability"] = qualification["target_capability"] = "qualified VM plan and route"
    qualification["reference_duration_ns"]["bulk"] = [19, 22]
    assert comparison_identity(run, run["scoring"]) == board
    run["scenarios"]["health"]["anchor"]["after"]["goodput"] = 110
    assert comparison_identity(run, run["scoring"]) == board
    run["scenarios"]["health"]["anchor"]["after"]["goodput"] = 115
    assert snapshot_scores(run) == {}
    run["scenarios"]["health"]["anchor"]["after"]["goodput"] = 100
    transfer = run["scenarios"]["health"]["reference_path"]["after"]["transfer"]["upload"]
    transfer["streams"] = 1
    assert snapshot_scores(run) == {}
    transfer["streams"] = 4
    target = run["scenarios"]["health"]["reference_path"]["after"]["target_cpu"]
    target["2"] = [4] * 5
    assert snapshot_scores(run) == {}
    del target["2"]
    assert snapshot_scores(run) == {}


def test_cycle_score_pairs_startup_with_workloads_before_taking_the_median():
    from harness.scoring import qualified_score

    run = qualified_snapshot()
    policy = run["scoring"]
    policy["methodology_version"] = 7
    policy["qualification"]["minimum_launches"] = 6
    results = {
        key: scenario["adapters"]["java/javalin"] for key, scenario in run["scenarios"].items()
    }
    # All workloads have three low and three high samples. The two middle
    # launch scores pair a low rate with fast startup and a high rate with slow startup.
    for result in results.values():
        result["launches"] = [
            {"launch": i, "median_goodput": 25 if i <= 3 else 400} for i in range(1, 7)
        ]
    startup = results["health"]["startup"][0]
    refs = policy["qualification"]["references"]["startup"]
    results["health"]["startup"] = []
    for i in range(6, 0, -1):
        factor = 0.25 if i in (3, 5, 6) else 4
        values = {key: ref * factor for key, ref in refs.items()}
        values["peak_rss_kib"] = int(values["peak_rss_kib"])
        results["health"]["startup"].append({**startup, **values, "launch": i})
    score = qualified_score(results, policy)
    assert score["bounds"] == pytest.approx([20.8, 80.2])
    assert score["displayed"] == 50.5
    assert [entry["total"] for entry in score["launch_scores"]] == pytest.approx(
        [20.8, 20.8, 26.74, 74.26, 80.2, 80.2]
    )
    assert score["middle_launches"] == [3, 4]
    for part in score["workload"]:
        assert [row["measurement"] for row in part["scored_inputs"]] == [25, 400]
        assert [row["launch"] for row in part["scored_inputs"]] == [3, 4]
        assert sum(row["points"] for row in part["scored_inputs"]) / 2 == part["contribution"]
    for part in score["startup"]:
        reference = refs[part["id"]]
        assert [row["measurement"] for row in part["scored_inputs"]] == [
            reference / 4,
            reference * 4,
        ]
    results["health"]["startup"][0]["launch"] = 5
    assert qualified_score(results, policy) is None
