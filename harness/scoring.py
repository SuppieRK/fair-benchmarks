"""Freeze qualified scores and their inputs when a snapshot is published."""

import hashlib
import json
import math
import re
from statistics import median

from harness.runtime import CONTROL_ID
from harness.snapshot_layout import expanded_cycle_snapshot
from harness.verify import SCENARIOS
from harness.window_quality import NETWORK_GATES, transfer_rate

SHA256 = re.compile(r"[a-f0-9]{64}")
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


def weighted_points(value, reference, weight, formula, lower_is_better):
    favored = reference if lower_is_better else value
    return (formula["floor"] + formula["span"] * favored / (value + reference)) * weight


def contribution(key, measurement, samples, reference, weight, formula, *, lower_is_better):
    def points(value):
        return weighted_points(value, reference, weight, formula, lower_is_better)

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


def cycle_score(results, startup, policy):
    numbers = range(1, 7)
    qualification = policy["qualification"]
    if qualification["minimum_launches"] != 6 or set(results) != set(SCENARIOS):
        return None

    metrics = [
        ("workloads", key, result["launches"], "median_goodput") for key, result in results.items()
    ] + [("startup", key, startup, key) for key in policy["startup"]]
    totals = dict.fromkeys(numbers, 0.0)
    parts = {"workloads": [], "startup": []}
    for group, key, samples, field in metrics:
        values = {entry.get("launch"): entry.get(field) for entry in samples}
        reference = qualification["references"][group].get(key)
        if (
            len(samples) != len(numbers)
            or set(values) != set(numbers)
            or not all(nonnegative(value) for value in values.values())
            or not nonnegative(reference)
            or reference == 0
        ):
            return None
        weight = policy["shares"][group] * policy[group][key]
        points = {
            i: weighted_points(value, reference, weight, policy["formula"], group == "startup")
            for i, value in values.items()
        }
        for i in numbers:
            totals[i] += points[i]
        parts[group].append(
            {
                "id": key,
                "reference": reference,
                "measurement": median(values.values()),
                "inputs_by_launch": {
                    i: {"launch": i, "measurement": values[i], "points": points[i]} for i in numbers
                },
            }
        )

    ordered = sorted(numbers, key=totals.get)
    middle = ordered[2:4]
    for group in parts.values():
        for part in group:
            inputs = part.pop("inputs_by_launch")
            part["scored_inputs"] = [inputs[i] for i in middle]
            part["contribution"] = median(inputs[i]["points"] for i in middle)
    total = median(totals.values())
    return {
        "total": total,
        "displayed": round(total, policy["precision"]),
        "precision": policy["precision"],
        "workload": parts["workloads"],
        "startup": parts["startup"],
        "bounds": [totals[ordered[0]], totals[ordered[-1]]],
        "middle_launches": middle,
        "launch_scores": [{"launch": i, "total": totals[i]} for i in numbers],
    }


def valid_startup_rss(current, peak):
    return type(current) is int and type(peak) is int and 0 < current <= peak


def qualified_score(results, policy):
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
            and valid_startup_rss(
                sample.get("rss_kib", sample.get("peak_rss_kib")), sample.get("peak_rss_kib")
            )
        )
    ]
    if policy["methodology_version"] == 1 or policy["methodology_version"] >= 7:
        return cycle_score(results, startup, policy)
    return score_across_windows(results, startup, policy)


def score_across_windows(results, startup, policy):
    qualification = policy["qualification"]
    refs = qualification["references"]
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


def bounded_samples(durations, limits):
    low, high = limits
    return (
        isinstance(durations, list)
        and len(durations) == 5
        and all(nonnegative(duration) and duration > 0 for duration in durations)
        and low <= median(durations) <= high
    )


def bounded_reference_phase(phase, bounds, cpus, methodology_version, generator_cpus=None):
    if not isinstance(phase, dict):
        return False
    if cpus is None:  # Frozen methodology 2 used one target CPU observation.
        return set(phase) == set(bounds) and all(
            bounded_samples(phase[name], limits) for name, limits in bounds.items()
        )
    generator = phase.get("generator_cpu")
    if generator_cpus is None:
        generator_passes = bounded_samples(generator, bounds["generator_cpu"])
    else:
        generator_passes = (
            bool(generator_cpus)
            and isinstance(generator, dict)
            and all(
                bounded_samples(generator.get(str(cpu)), bounds["generator_cpu"])
                for cpu in generator_cpus
            )
        )
    cores = phase.get("target_cpu")
    return (
        generator_passes
        and bool(cpus)
        and isinstance(cores, dict)
        and set(cores) == {str(cpu) for cpu in cpus}
        and all(bounded_samples(samples, bounds["target_cpu"]) for samples in cores.values())
        and all(bounded_samples(phase.get(name), bounds[name]) for name in ("small", "bulk"))
        and all(
            transfer_rate(phase, direction, NETWORK_GATES[methodology_version].minimum_seconds)
            for direction in ("upload", "download")
        )
    )


def stable_target_environment(scenario):
    reference = scenario.get("reference_path") or {}
    readings = [
        (reference.get(phase) or {}).get("target_environment") for phase in ("before", "after")
    ]
    before, after = readings
    return (
        isinstance(before, dict)
        and before == after
        and isinstance(before.get("kernel"), str)
        and bool(before["kernel"])
        and bool(scenario.get("adapters"))
        and all(
            before["kernel"] == (adapter.get("target") or {}).get("kernel")
            for adapter in scenario["adapters"].values()
        )
        and isinstance(before.get("packages_sha256"), str)
        and bool(SHA256.fullmatch(before["packages_sha256"]))
    )


def bounded_reference(scenario, bounds, methodology_version, generator_cpus=None):
    readings = scenario.get("reference_path")
    cpus = None
    if methodology_version == 1 or methodology_version >= 3:
        candidate = next(iter(scenario["adapters"].values()))
        cpus = (candidate.get("target") or {}).get("cpu_ids") or []
    if not isinstance(readings, dict) or set(readings) != {"before", "after"}:
        return False
    return all(
        bounded_reference_phase(phase, bounds, cpus, methodology_version, generator_cpus)
        for phase in readings.values()
    )


def valid_band(limits):
    return (
        isinstance(limits, list)
        and len(limits) == 2
        and all(nonnegative(limit) for limit in limits)
        and limits[0] <= limits[1]
    )


def qualified_anchor(records, qualification, workload, version):
    identity = qualification.get("anchor_build") or {}
    limits = qualification.get("anchor_goodput", {}).get(workload)
    drift = qualification.get("anchor_max_relative_drift")
    one_control = version == 1 or version >= 7
    if (
        identity.get("id") != CONTROL_ID
        or not all(
            SHA256.fullmatch(identity.get(key) or "")
            for key in ("build_sha256", "dependencies_sha256")
        )
        or not valid_band(limits)
        or not one_control
        and not nonnegative(drift)
        or not records
        or set(records) != ({"before"} if one_control else {"before", "after"})
    ):
        return False
    rates = [qualified_control_rate(record, identity, limits) for record in records.values()]
    if None in rates:
        return False
    return one_control or max(rates) - min(rates) <= drift * min(rates)


def qualified_control_rate(record, identity, limits):
    if (
        not record
        or record.get("status") != "measured"
        or any(record.get(key) != value for key, value in identity.items())
    ):
        return None
    rate = record.get("goodput")
    return rate if nonnegative(rate) and rate > 0 and limits[0] <= rate <= limits[1] else None


def runner_capability(host):
    runner = host.get("runner") or {}
    if (
        runner.get("environment") == "github-hosted"
        and runner.get("label")
        and host.get("architecture")
        and nonnegative(host.get("cpu_capacity"))
        and host["cpu_capacity"] > 0
    ):
        return {
            "architecture": host["architecture"],
            "cpu_capacity": host["cpu_capacity"],
            "label": runner["label"],
        }
    return None


def measurement_succeeded(snapshot):
    if snapshot.get("cycle", {}).get("target_contract_version") not in (3, 4, 5, 6):
        return snapshot.get("conclusion") == "success"
    outcomes = snapshot.get("outcomes") or {}
    return outcomes.get("measurement") == "success"


def matches_measurement_policy(snapshot, qualification):
    minimum = qualification.get("minimum_launches")
    if (
        type(minimum) is not int
        or qualification.get("harness_revision") != snapshot["harness_revision"]
    ):
        return False
    if snapshot.get("cycle", {}).get("target_contract_version") in (3, 4, 5, 6) and not all(
        stable_target_environment(scenario or {}) for scenario in snapshot["scenarios"].values()
    ):
        return False
    if snapshot["methodology_version"] == 1 or snapshot["methodology_version"] >= 7:
        if (
            minimum != 6
            or not measurement_succeeded(snapshot)
            or not all(snapshot["cycle"]["phases"].values())
        ):
            return False
    elif minimum < 9:
        return False
    bounds = qualification.get("reference_duration_ns")
    return (
        isinstance(bounds, dict)
        and set(bounds) == {"small", "bulk", "target_cpu", "generator_cpu"}
        and all(valid_band(limits) for limits in bounds.values())
    )


def qualified_control_bundle(snapshot, qualification):
    if snapshot.get("cycle", {}).get("target_contract_version") not in (3, 4, 5, 6):
        return True
    wheelhouse = (qualification.get("anchor_build") or {}).get("wheelhouse_sha256")
    control = snapshot.get("bundles", {}).get("control", {})
    return (
        isinstance(wheelhouse, str)
        and bool(SHA256.fullmatch(wheelhouse))
        and wheelhouse == control.get("wheelhouse_sha256")
    )


def comparison_inputs(snapshot):
    seeds = {key: (record or {}).get("seed") for key, record in snapshot["scenarios"].items()}
    orders = {(record or {}).get("order_seed") for record in snapshot["scenarios"].values()}
    if len(orders) != 1 or set(seeds) != set(SCENARIOS):
        return None
    seeds["order"] = orders.pop()
    if not all(
        isinstance(seed, str) and re.fullmatch(r"[a-f0-9]{32}", seed) for seed in seeds.values()
    ):
        return None
    encoded = json.dumps(seeds, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def workload_qualification_settings(profile, version):
    settings = dict(profile)
    if "load_cpus" in settings:
        settings["load_cores"] = len(settings.pop("load_cpus"))
    if version == 1 or version >= 9:
        settings.pop("concurrency", None)
    return settings


def qualified_workload(snapshot, qualification, workload):
    scenario = snapshot["scenarios"][workload]
    if not scenario:
        return False
    profile = scenario["load_profile"]
    load_cpus = profile["load_cpus"]
    expected_runner = qualification.get("runner_profiles", {}).get(workload)
    version = snapshot["methodology_version"]
    expected_profile = qualification.get("load_profiles", {}).get(workload)
    if not isinstance(expected_profile, dict):
        return False
    check_selected_cores = snapshot.get("cycle", {}).get("target_contract_version", 0) >= 4
    return (
        workload_qualification_settings(profile, version)
        == workload_qualification_settings(expected_profile, version)
        and bool(expected_runner)
        and runner_capability(scenario.get("generator_host") or {}) == expected_runner
        and qualified_anchor(scenario.get("anchor"), qualification, workload, version)
        and bounded_reference(
            scenario,
            qualification["reference_duration_ns"],
            version,
            load_cpus if check_selected_cores else None,
        )
    )


def qualified_environment(snapshot, qualification):
    snapshot = expanded_cycle_snapshot(snapshot)
    scenarios = snapshot["scenarios"]
    expected_profiles = qualification.get("load_profiles", {})
    if snapshot.get("schema", 1) == 1:
        return qualification["methodology_sha256"] == snapshot["methodology_sha256"] and all(
            scenario and scenario["load_profile"] == expected_profiles.get(key)
            for key, scenario in scenarios.items()
        )
    version = snapshot["methodology_version"]
    if (version == 1 or version >= 7) and (
        not (digest := comparison_inputs(snapshot))
        or digest != qualification.get("comparison_inputs_sha256")
    ):
        return False
    if not qualified_control_bundle(snapshot, qualification):
        return False
    if not matches_measurement_policy(snapshot, qualification):
        return False
    return all(qualified_workload(snapshot, qualification, workload) for workload in scenarios)


def matching_qualification(snapshot, policy):
    qualification = policy.get("qualification")
    target_key = "target_capability" if snapshot.get("schema") == 2 else "target_fingerprint"
    if (
        not qualification
        or not snapshot["target_fingerprint"]
        or policy["methodology_version"] != snapshot["methodology_version"]
        or not snapshot.get(target_key)
        or qualification.get(target_key) != snapshot[target_key]
        or not qualified_environment(snapshot, qualification)
    ):
        return None
    return qualification


def comparison_identity(snapshot, policy):
    if policy is None or matching_qualification(snapshot, policy) is None:
        return None
    qualification = policy["qualification"]
    comparison = {
        key: policy[key]
        for key in ("methodology_version", "formula", "precision", "shares", "workloads", "startup")
    }
    comparison.update(
        comparison_epoch=policy.get("comparison_epoch", 1),
        qualification={
            key: qualification[key]
            for key in (
                "harness_revision",
                "target_capability",
                "load_profiles",
                "runner_profiles",
                "references",
                "anchor_build",
            )
        },
    )
    if snapshot["methodology_version"] == 1 or snapshot["methodology_version"] >= 7:
        comparison["comparison_inputs_sha256"] = qualification["comparison_inputs_sha256"]
    if snapshot["methodology_version"] == 1 or snapshot["methodology_version"] >= 9:
        comparison["qualification"]["load_profiles"] = {
            name: workload_qualification_settings(profile, snapshot["methodology_version"])
            for name, profile in qualification["load_profiles"].items()
        }
    comparison["exclusions"] = {
        key: sorted(set(names)) for key, names in policy.get("exclusions", {}).items() if names
    }
    content = json.dumps(comparison, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(content.encode()).hexdigest()


def snapshot_scores(snapshot):
    policy = snapshot["scoring"]
    if policy is None:
        return {}
    check_policy(policy)
    if matching_qualification(snapshot, policy) is None:
        return {}
    scenarios = snapshot["scenarios"]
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
