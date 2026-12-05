from copy import deepcopy
from pathlib import Path

import pytest

from harness.runtime import read_json
from harness.scoring import median_interval, snapshot_scores
from harness.verify import SCENARIOS


def qualified_snapshot():
    policy = read_json(Path("site/scoring.json"))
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
        "methodology_version": 2,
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


def test_excludes_a_documented_unranked_adapter_even_when_its_windows_pass():
    run = qualified_snapshot()
    for scenario in run["scenarios"].values():
        scenario["adapters"]["java/jooby"] = scenario["adapters"].pop("java/javalin")
    assert snapshot_scores(run) == {}


def test_versioned_score_uses_same_harness_runner_and_path_bounds():
    run = qualified_snapshot()
    run.update(schema=2, harness_revision="f" * 64)
    qualification = run["scoring"]["qualification"]
    qualification["harness_revision"] = run["harness_revision"]
    qualification["runner_profiles"] = {key: {"architecture": "x86_64"} for key in SCENARIOS}
    qualification["reference_duration_ns"] = {"small": [9, 11], "bulk": [19, 21]}
    for key, result in run["scenarios"].items():
        result["load_profile"] = {**result["load_profile"], "load_cpus": [0, 2]}
        qualification["load_profiles"][key] = {"seconds": 20, "warmup_seconds": 30, "load_cores": 2}
        result["generator_host"] = {"architecture": "x86_64"}
        result["reference_path"] = {
            phase: {"small": [10] * 5, "bulk": [20] * 5} for phase in ("before", "after")
        }
    assert snapshot_scores(run)["java/javalin"]["displayed"] == 50.5
    run["scenarios"]["health"]["reference_path"]["after"]["bulk"][0] = 22
    assert snapshot_scores(run) == {}
