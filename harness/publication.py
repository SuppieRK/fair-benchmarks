"""Build a public snapshot from the evidence of one Actions run attempt."""

import json
import re
import shutil
import tarfile
from tempfile import TemporaryFile

from harness.runtime import read_json, sha256_file, write_json
from harness.verify import SCENARIOS

SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
WINDOW = re.compile(r"windows/measurement-[1-9]\d*/window\.json", re.ASCII)
TARGET_DOCUMENTS = {"target/host.json", "runtime-profile.json", "target/startup.ndjson"}
GENERATOR_HOST = "generator-host.json"
CONTROLLER_DOCUMENTS = {"profile.json", "remote-target.json", "result.json", GENERATOR_HOST}
TARGET_ARCHIVE = "remote-target.tar.gz"
LOAD_FIELDS = ("concurrency", "seconds", "warmup_seconds", "load_cpus")
WINDOW_FIELDS = (
    "verdict",
    "goodput",
    "goodput_count",
    "goodput_unit",
    "measured_seconds",
    "issued",
    "correct",
    "correct_completion_share",
    "p95_ms",
    "latency_scope",
    "wrong",
    "outstanding_at_cutoff",
    "unresolved_after_drain",
    "missing_after_drain",
    "late_correct",
    "errors",
    "generator_busy",
    "generator_cpu_seconds",
    "generator_peak_rss_kib",
    "target_busy",
)


def take(record, fields):
    return {key: record[key] for key in fields if key in record}


def evidence_documents(archive, selected, target_spool=None):
    documents = {}
    seen = set()
    for member in archive:
        if not member.name.startswith("evidence/"):
            continue
        name = member.name.removeprefix("evidence/")
        nested_target = target_spool is not None and name == TARGET_ARCHIVE
        if not nested_target and not selected(name):
            continue
        if name in seen or not member.isfile():
            raise ValueError(f"Duplicate or invalid evidence file {name}")
        seen.add(name)
        with archive.extractfile(member) as file:
            if nested_target:
                shutil.copyfileobj(file, target_spool)
            elif member.size <= 10 * 1024**2:
                documents[name] = file.read()
            else:
                raise ValueError(f"Oversized evidence document {name}")
    return documents


def document(documents, name):
    return json.loads(documents[name]) if name in documents else {}


def public_host(host):
    details = take(host, ("architecture", "kernel", "os", "cpu_ids", "cpu_models"))
    details.update(
        take(
            host.get("resource_limits", {}),
            (
                "cpu_capacity",
                "memory_limit_bytes",
                "machine_memory_bytes",
            ),
        )
    )
    details["filesystem"] = (host.get("workspace_filesystem") or {}).get("type")
    runner = host.get("github_actions") or {}
    details["runner"] = take(runner, ("label", "environment", "image_os", "image_version"))
    return details


def startup_attempts(documents):
    records = [
        json.loads(line) for line in documents.get("target/startup.ndjson", b"").splitlines()
    ]
    return [
        {
            **take(
                record,
                (
                    "attempt",
                    "status",
                    "readiness_probe",
                    "health_elapsed_ns",
                    "readiness_elapsed_ns",
                    "representative_elapsed_ns",
                    "resource_scope",
                ),
            ),
            **take(
                record.get("resources") or {}, ("cpu_seconds", "peak_rss_kib", "peak_memory_bytes")
            ),
        }
        for record in records
    ]


def target_details(spool):
    if spool.tell() == 0:
        return {}
    spool.seek(0)
    with tarfile.open(fileobj=spool, mode="r|gz") as target:
        documents = evidence_documents(target, TARGET_DOCUMENTS.__contains__)
    return {
        "target": public_host(document(documents, "target/host.json")),
        "runtime": take(
            document(documents, "runtime-profile.json"), ("version", "flags", "framework_version")
        ),
        "startup": startup_attempts(documents),
    }


def sample_window(documents, sample):
    name = sample["evidence"]
    if not WINDOW.fullmatch(name):
        raise ValueError("Invalid measurement evidence path")
    window = document(documents, name)
    if (
        not window
        or window.get("verdict") != sample["verdict"]
        or window.get("goodput") != sample.get("goodput")
    ):
        raise ValueError(f"Measurement evidence does not match the result for {name}")
    summary = take(window, WINDOW_FIELDS)
    summary["delivery"] = take(
        window.get("groups", {}).get("deliveries", {}),
        (
            "expected",
            "correct",
            "correct_completion_share",
            "outstanding_at_cutoff",
            "missing_after_drain",
        ),
    )
    for boundary in ("target_before", "target_after"):
        summary[boundary] = take(
            window.get(boundary, {}),
            (
                "cpu_seconds",
                "rss_kib",
                "peak_rss_kib",
                "memory_bytes",
                "peak_memory_bytes",
            ),
        )
    return summary


def read_evidence(path, cohort):
    checksum = path.with_suffix(".gz.sha256").read_text(encoding="utf-8").split()
    if len(checksum) != 2 or checksum[1] != path.name or sha256_file(path) != checksum[0]:
        raise ValueError(f"Evidence checksum mismatch for {path.parent.name}")
    with tarfile.open(path, "r|gz") as archive, TemporaryFile() as spool:
        documents = evidence_documents(
            archive, lambda name: name in CONTROLLER_DOCUMENTS or WINDOW.fullmatch(name), spool
        )
        profile = document(documents, "profile.json")
        deployment = document(documents, "remote-target.json")
        result = document(documents, "result.json")
        scenario, revision = cohort["scenario"], cohort["revision"]
        if (
            profile.get("scenario") != scenario
            or profile.get("target_mode") != "external"
            or deployment.get("revision", revision) != revision
            or not result
        ):
            raise ValueError(f"Evidence does not match the cohort for {scenario}")
        load_profile = cohort["load_profile"]
        expected = {
            **take(load_profile, (*LOAD_FIELDS, "fixture_rate")),
            "repetitions": load_profile["repeat"],
        }
        if any(profile.get(key) != value for key, value in expected.items()) or (
            result["status"] == "measured"
            and (profile.get("seed") != cohort["seed"] or deployment.get("revision") != revision)
        ):
            raise ValueError(f"Evidence load or seed does not match the cohort for {scenario}")
        return profile["adapter"], {
            "status": result["status"],
            "failure": take(result.get("failure") or {}, ("type", "stage")),
            "median_goodput": result.get("median_goodput"),
            "rank_eligible": profile.get("rank_eligible") is True,
            "windows": [sample_window(documents, sample) for sample in result["windows"]],
            "warmups": [sample["verdict"] for sample in result["warmups"]],
            "generator": profile.get("generator"),
            "deployment": take(deployment, ("declared_machine", "traffic_protocol")),
            "generator_host": public_host(document(documents, GENERATOR_HOST)),
            "sha256": checksum[0],
            **target_details(spool),
        }


def adapter_id(adapter):
    language, name = adapter["language"], adapter["adapter"]
    if not SLUG.fullmatch(language) or not SLUG.fullmatch(name):
        raise ValueError("Invalid adapter name in cohort")
    return f"{language}/{name}"


def collect_scenario(directory, scenario, identity, release):
    cohort = read_json(directory / "cohort.json")
    if any(cohort.get(key) != value for key, value in {"scenario": scenario, **identity}.items()):
        raise ValueError(f"Cohort identity does not match the run for {scenario}")
    adapters = [adapter_id(adapter) for adapter in cohort["adapters"]]
    exit_codes = {adapter_id(outcome): outcome["exit_code"] for outcome in cohort["outcomes"]}
    if (
        len(set(adapters)) != len(adapters)
        or len(exit_codes) != len(cohort["outcomes"])
        or not exit_codes.keys() <= set(adapters)
    ):
        raise ValueError(f"Invalid adapter roster for {scenario}")
    results = {
        adapter: {"status": "missing", "exit_code": exit_codes.get(adapter)} for adapter in adapters
    }
    for archive in sorted(directory.glob("*/evidence.tar.gz")):
        adapter, result = read_evidence(archive, cohort)
        if adapter not in results or "sha256" in results[adapter]:
            raise ValueError(f"Unexpected or duplicate evidence for {adapter} in {scenario}")
        asset = f"{scenario}--{adapter.replace('/', '--')}.tar.gz"
        shutil.copyfile(archive, release / asset)
        results[adapter].update(result, asset=asset)
    return {
        "load_profile": cohort["load_profile"],
        "seed": cohort["seed"],
        "generator_host": public_host(read_json(directory / GENERATOR_HOST))
        if (directory / GENERATOR_HOST).is_file()
        else {},
        "adapters": results,
    }


def build_snapshot(artifacts, release, run, scoring=None, *, publication_revision=None):
    identity = {
        "revision": run["head_sha"],
        "github_run_id": str(run["id"]),
        "github_run_attempt": str(run["run_attempt"]),
    }
    release.mkdir()
    scenarios = {}
    for scenario in SCENARIOS:
        directory = artifacts / f"benchmark-{scenario}-{run['run_attempt']}"
        scenarios[scenario] = (
            collect_scenario(directory, scenario, identity, release) if directory.is_dir() else None
        )
    if not any(scenario and scenario["adapters"] for scenario in scenarios.values()):
        raise ValueError("This attempt has no cohort evidence to publish")
    rosters = {frozenset(scenario["adapters"]) for scenario in scenarios.values() if scenario}
    if len(rosters) != 1:
        raise ValueError("Scenario cohorts do not have the same adapter roster")
    snapshot = {
        "schema": 1,
        "run_id": run["id"],
        "attempt": run["run_attempt"],
        "revision": run["head_sha"],
        "publication_revision": publication_revision,
        "started_at": run["run_started_at"],
        "conclusion": run["conclusion"],
        "scoring": scoring,
        "scenarios": scenarios,
    }
    write_json(release / "snapshot.json", snapshot)
