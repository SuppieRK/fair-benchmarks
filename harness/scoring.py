"""Freeze qualified scores and their inputs when a snapshot is published."""

import hashlib
import json
import math
from statistics import median

from harness.verify import SCENARIOS

LEGACY_STARTUP_FIELDS = {"readiness_elapsed_ns", "cpu_seconds", "peak_memory_bytes"}
STARTUP_FIELDS = {"readiness_elapsed_ns", "cpu_seconds", "peak_rss_kib"}


def nonnegative(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def median_interval(values, alpha=0.05, *, upper_values=None):
    """Exact or conservative median interval from independent launch blocks."""
    ordered = sorted(values)
    upper = sorted(upper_values) if upper_values is not None else ordered
    count = len(ordered)
    for trim in reversed(range((count + 1) // 2)):
        tail_probability = 2 * sum(math.comb(count, k) for k in range(trim + 1)) / 2**count
        if tail_probability <= alpha:
            return {"low": ordered[trim], "high": upper[-1 - trim], "confidence": 1 - alpha}
    return None


def valid_weights(weights, keys):
    return (
        weights.keys() == set(keys)
        and all(map(nonnegative, weights.values()))
        and math.isclose(sum(weights.values()), 1)
    )


def check_policy(policy):
    formula = policy["formula"]
    if (
        formula["normalization"] != "bounded-ratio"
        or formula["aggregation"] != "weighted-arithmetic"
        or not all(nonnegative(formula[key]) for key in ("floor", "span"))
        or formula["span"] <= 0
        or not valid_weights(policy["shares"], ("workloads", "startup"))
        or not valid_weights(policy["workloads"], SCENARIOS)
        or not (
            valid_weights(policy["startup"], STARTUP_FIELDS)
            or valid_weights(policy["startup"], LEGACY_STARTUP_FIELDS)
        )
        or type(policy["precision"]) is not int
        or not 0 <= policy["precision"] <= 4
    ):
        raise ValueError("Invalid benchmark scoring formula or weights")


def contribution(key, measurement, samples, reference, weight, formula, *, lower_is_better):
    def points(value):
        favored = reference if lower_is_better else value
        return (formula["floor"] + formula["span"] * favored / (value + reference)) * weight

    lower, upper = zip(*samples, strict=True)
    interval = median_interval(
        lower,
        alpha=0.05 / (len(SCENARIOS) + len(STARTUP_FIELDS)),
        upper_values=upper,
    )
    bounds = None
    if interval:
        bounds = sorted((points(interval["low"]), points(interval["high"])))
    return {
        "id": key,
        "measurement": measurement,
        "reference": reference,
        "contribution": points(measurement),
        "bounds": bounds,
    }


def qualified_score(results, policy):
    qualification = policy["qualification"]
    refs = qualification["references"]
    if any(result.get("eligible_windows") is not True for result in results.values()):
        return None
    startup = [
        sample
        for sample in results["health"].get("startup", [])
        if sample["status"] == "ready"
        and sample.get("attempt") == 1
        and (
            "peak_rss_kib" not in policy["startup"]
            or sample.get("resource_scope") == "adapter PID and its threads"
        )
    ]
    metrics = {
        "workloads": {
            key: (
                result["median_goodput"],
                [launch["goodput_range"] for launch in result["launches"]],
            )
            for key, result in results.items()
        },
        "startup": {
            key: (None, [(sample.get(key), sample.get(key)) for sample in startup])
            for key in policy["startup"]
        },
    }
    parts = {}
    for group, values in metrics.items():
        parts[group] = []
        for key, (point, samples) in values.items():
            reference = refs[group].get(key)
            if (
                len(samples) < qualification["minimum_launches"]
                or not all(sample and all(map(nonnegative, sample)) for sample in samples)
                or not nonnegative(reference)
                or reference == 0
            ):
                return None
            parts[group].append(
                contribution(
                    key,
                    median(low for low, _ in samples) if point is None else point,
                    samples,
                    reference,
                    policy["shares"][group] * policy[group][key],
                    policy["formula"],
                    lower_is_better=group == "startup",
                )
            )
    contributions = parts["workloads"] + parts["startup"]
    if any(part["bounds"] is None for part in contributions):
        return None
    total = sum(part["contribution"] for part in contributions)
    bounds = [sum(part["bounds"][index] for part in contributions) for index in range(2)]
    return {
        "total": total,
        "displayed": round(total, policy["precision"]),
        "precision": policy["precision"],
        "workload": parts["workloads"],
        "startup": parts["startup"],
        "bounds": bounds,
    }


def qualified_environment(snapshot, qualification):
    if snapshot.get("schema", 1) == 1:
        return qualification["methodology_sha256"] == snapshot["methodology_sha256"]
    if (
        qualification.get("harness_revision") != snapshot["harness_revision"]
        or type(qualification.get("minimum_launches")) is not int
        or qualification["minimum_launches"] < 9
    ):
        return False
    expected_runner = qualification.get("runner_profiles", {})
    expected_profiles = qualification.get("load_profiles", {})
    bounds = qualification.get("reference_duration_ns", {})
    if not isinstance(bounds, dict) or set(bounds) != {"small", "bulk"}:
        return False
    for workload, scenario in snapshot["scenarios"].items():
        if not scenario:
            return False
        profile = dict(scenario["load_profile"])
        profile["load_cores"] = len(profile.pop("load_cpus"))
        if profile != expected_profiles.get(workload):
            return False
        if scenario.get("generator_host") != expected_runner.get(workload):
            return False
        checks = scenario.get("reference_path")
        if not isinstance(checks, dict) or set(checks) != {"before", "after"}:
            return False
        for readings in checks.values():
            if not isinstance(readings, dict) or set(readings) != set(bounds):
                return False
            for name, durations in readings.items():
                limits = bounds[name]
                if (
                    not isinstance(limits, list)
                    or len(limits) != 2
                    or not all(nonnegative(limit) for limit in limits)
                    or limits[0] > limits[1]
                    or not isinstance(durations, list)
                    or len(durations) != 5
                    or not all(nonnegative(d) and limits[0] <= d <= limits[1] for d in durations)
                ):
                    return False
    return True


def comparison_identity(snapshot, policy):
    if (
        not isinstance(policy, dict)
        or not policy.get("qualification")
        or not snapshot["target_fingerprint"]
        or policy["methodology_version"] != snapshot["methodology_version"]
        or policy["qualification"]["target_fingerprint"] != snapshot["target_fingerprint"]
        or not qualified_environment(snapshot, policy["qualification"])
    ):
        return None
    content = json.dumps(policy, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(content.encode()).hexdigest()


def snapshot_scores(snapshot):
    policy = snapshot["scoring"]
    if policy is None:
        return {}
    check_policy(policy)
    qualification = policy["qualification"]
    scenarios = snapshot["scenarios"]
    if (
        not qualification
        or not snapshot["target_fingerprint"]
        or policy["methodology_version"] != snapshot["methodology_version"]
        or not qualified_environment(snapshot, qualification)
        or qualification["target_fingerprint"] != snapshot["target_fingerprint"]
        or snapshot.get("schema", 1) == 1
        and any(
            not scenario or scenario["load_profile"] != qualification["load_profiles"].get(key)
            for key, scenario in scenarios.items()
        )
    ):
        return {}
    adapters = next(iter(scenarios.values()))["adapters"]
    excluded = {adapter for names in policy.get("exclusions", {}).values() for adapter in names}
    return {
        adapter: score
        for adapter in adapters
        if adapter not in excluded
        and (
            score := qualified_score(
                {key: scenario["adapters"][adapter] for key, scenario in scenarios.items()}, policy
            )
        )
        is not None
    }
