"""Publish reviewed benchmark releases and record withdrawals in their index."""

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

from harness.benchmark_hosting import COHORT_FILE, GENERATOR_INVENTORY
from harness.benchmark_identity import measured_target_contract, measurement_revision
from harness.benchmark_run import completed_attempt, github
from harness.publication import (
    SNAPSHOT,
    build_snapshot,
    completed_cycle_step,
    cycle_stage,
    matching_contract,
)
from harness.runtime import read_json, sha256_file
from harness.verify import SCENARIOS

INDEX_BRANCH = "benchmark-release-index"
INDEX_FILE = "benchmark-releases.json"
RELEASE_TAG = re.compile(r"benchmark-[1-9]\d*-[1-9]\d*", re.ASCII)
INDEX_IDENTITY = {
    "tag": RELEASE_TAG,
    "revision": re.compile(r"[0-9a-f]{40}"),
    "digest": re.compile(r"sha256:[0-9a-f]{64}"),
}


def run_attempt(repository, run_id, attempt):
    return completed_attempt(repository, run_id, attempt, request=github)


def attempt_outcomes(repository, run_id, attempt):
    lines = github(
        "api",
        "--paginate",
        f"repos/{repository}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100",
        "--jq",
        ".jobs[] | {name, conclusion, steps: [.steps[]? | {name, conclusion}]} | @json",
    )
    jobs = {job["name"]: job for job in map(json.loads, lines.splitlines())}
    benchmark = jobs.get("Benchmark one server", {})
    steps = {step["name"]: step["conclusion"] for step in benchmark.get("steps", [])}
    cleanup = (
        steps.pop("Power off the persistent target or delete disposable resources", "unknown"),
        jobs.get("Verify the benchmark target is released", {}).get("conclusion", "unknown"),
    )
    cleanup_outcome = next(
        (status for status in cleanup if status not in {"success", "skipped"}),
        "success" if "success" in cleanup else "skipped",
    )
    measurement = steps.get("Measure and checkpoint all seven workloads", "unknown")
    cycle_step = measurement
    if measurement == "success":
        audit = steps.pop("Audit the manifest after an interrupted controller", "unknown")
        failures = [status for status in steps.values() if status not in {"success", "skipped"}]
        if audit != "success":
            failures.append(audit)
        benchmark_status = benchmark.get("conclusion") or "unknown"
        cleanup_only_failure = benchmark_status == "failure" and cleanup[0] in {
            "failure",
            "cancelled",
            "timed_out",
        }
        if benchmark_status != "success" and not cleanup_only_failure:
            failures.append(benchmark_status)
        measurement = next(iter(failures), measurement)
    return {"measurement": measurement, "cleanup": cleanup_outcome, "cycle_step": cycle_step}


def repository_lookup(repository, selection, value):
    owner, name = repository.split("/")
    query = (
        "query($owner:String!,$name:String!,$value:String!){"
        "repository(owner:$owner,name:$name){result:" + selection + "}}"
    )
    return json.loads(
        github(
            "api",
            "graphql",
            "-f",
            f"query={query}",
            "-f",
            f"owner={owner}",
            "-f",
            f"name={name}",
            "-f",
            f"value={value}",
            "--jq",
            ".data.repository.result | @json",
        )
    )


def find_release(repository, tag):
    # The authenticated GraphQL lookup also resolves unpublished drafts by their pending tag.
    entry = repository_lookup(repository, "release(tagName:$value){databaseId}", tag)
    if entry is None:
        return None
    release = json.loads(github("api", f"repos/{repository}/releases/{entry['databaseId']}"))
    if release["tag_name"] != tag:
        raise ValueError("Release lookup returned another tag")
    return release


def published_assets(release):
    return {
        asset["name"]: asset["digest"]
        for asset in release["assets"]
        if asset["state"] == "uploaded"
    }


def verify_published(repository, release, run):
    if not release or release["immutable"] is not True:
        raise ValueError("The published benchmark release is not immutable")
    if tag_commit(repository, release["tag_name"]) != run["head_sha"]:
        raise ValueError("The release tag does not point to the measured revision")
    manifest = next((asset for asset in release["assets"] if asset["name"] == SNAPSHOT), None)
    if manifest is None:
        raise ValueError("The published release has no snapshot")
    contents = github(
        "api",
        f"repos/{repository}/releases/assets/{manifest['id']}",
        "-H",
        "Accept: application/octet-stream",
    )
    snapshot = json.loads(contents)
    if snapshot.get("schema") not in {1, 2} or (
        snapshot["run_id"],
        snapshot["attempt"],
        snapshot["revision"],
    ) != (run["id"], run["run_attempt"], run["head_sha"]):
        raise ValueError("The published snapshot does not match the benchmark run")
    if not matching_contract(run, snapshot.get("cycle", {})):
        raise ValueError("Published target contract differs from the measured Git tree")
    expected = expected_evidence_assets(snapshot, run)
    expected[SNAPSHOT] = "sha256:" + hashlib.sha256(contents).hexdigest()
    if published_assets(release) != expected:
        raise ValueError("The published release does not match its evidence digests")


def expected_evidence_assets(snapshot, run):
    results = [
        record
        for scenario in snapshot["scenarios"].values()
        if scenario
        for record in (*scenario["adapters"].values(), *(scenario.get("anchor") or {}).values())
    ]
    expected = {
        record["asset"]: f"sha256:{record['sha256']}" for record in results if "asset" in record
    }
    bundles = snapshot.get("bundles") or {}
    if (
        run.get("target_contract_version") in (3, 4, 5, 6)
        and any(
            record.get("status") == "measured"
            or any(launch["status"] == "measured" for launch in record.get("launches", []))
            for record in results
        )
        and set(bundles) != {"candidate", "control"}
    ):
        raise ValueError("Published measured attempt lacks its candidate or control bundle")
    for role, bundle in bundles.items():
        if role not in {"candidate", "control"} or bundle["asset"] != f"{role}.tar.gz":
            raise ValueError("Invalid bundle name in release manifest")
        expected[bundle["asset"]] = f"sha256:{bundle['sha256']}"
    return expected


def require_immutable_releases(repository):
    settings = json.loads(github("api", f"repos/{repository}/immutable-releases"))
    if settings.get("enabled") is not True:
        raise ValueError("Enable immutable releases before publishing benchmark results")


def check_publication_access(repository):
    require_immutable_releases(repository)
    endpoint = f"repos/{repository}/rules/branches/{INDEX_BRANCH}"
    lines = github("api", "--paginate", endpoint, "--jq", ".[] | @json")
    expected = {
        "creation": "always",
        "update": "always",
        "deletion": "never",
        "non_fast_forward": "never",
    }
    rulesets = {}
    found = set()
    for rule in map(json.loads, lines.splitlines()):
        kind = rule["type"]
        ruleset_id = rule["ruleset_id"]
        if ruleset_id not in rulesets:
            settings = json.loads(github("api", f"repos/{repository}/rulesets/{ruleset_id}"))
            rulesets[ruleset_id] = settings.get("current_user_can_bypass")
        mode = rulesets[ruleset_id]
        if kind not in expected and mode != "always":
            raise ValueError(f"Cannot verify direct publication under additional index rule {kind}")
        if kind in expected and mode != expected[kind]:
            raise ValueError(
                f"Publisher requires bypass mode {expected[kind]} for index rule {kind}"
            )
        found.add(kind)
    if missing := expected.keys() - found:
        raise ValueError(f"Missing release index protections: {', '.join(sorted(missing))}")


def ensure_release_index(repository):
    ref = f"refs/heads/{INDEX_BRANCH}"
    refs = json.loads(github("api", f"repos/{repository}/git/matching-refs/heads/{INDEX_BRANCH}"))
    if not any(item["ref"] == ref for item in refs):
        tree = (
            github(
                "api",
                "--method",
                "POST",
                f"repos/{repository}/git/trees",
                "-f",
                f"tree[][path]={INDEX_FILE}",
                "-f",
                "tree[][mode]=100644",
                "-f",
                "tree[][type]=blob",
                "-f",
                "tree[][content]=[]",
                "--jq",
                ".sha",
            )
            .strip()
            .decode("ascii")
        )
        root = (
            github(
                "api",
                "--method",
                "POST",
                f"repos/{repository}/git/commits",
                "-f",
                "message=Initialize benchmark release index",
                "-f",
                f"tree={tree}",
                "--jq",
                ".sha",
            )
            .strip()
            .decode("ascii")
        )
        github(
            "api",
            "--method",
            "POST",
            f"repos/{repository}/git/refs",
            "-f",
            f"ref={ref}",
            "-f",
            f"sha={root}",
        )


def read_release_index(repository):
    endpoint = f"repos/{repository}/contents/{INDEX_FILE}"
    current = json.loads(
        github(
            "api",
            f"{endpoint}?ref={INDEX_BRANCH}",
            "-H",
            "Accept: application/vnd.github.object+json",
        )
    )
    if current.get("encoding") == "none":
        contents = github(
            "api",
            f"repos/{repository}/git/blobs/{current['sha']}",
            "-H",
            "Accept: application/vnd.github.raw+json",
        )
    else:
        contents = base64.b64decode(current["content"])
    return current["sha"], validate_index(json.loads(contents))


def validate_index(records):
    if not isinstance(records, list):
        raise ValueError("The release index must contain a list of records")
    tags = set()
    for record in records:
        if not isinstance(record, dict) or any(
            not isinstance(record.get(key), str) or not pattern.fullmatch(record[key])
            for key, pattern in INDEX_IDENTITY.items()
        ):
            raise ValueError("Invalid benchmark release index identity")
        if record["tag"] in tags:
            raise ValueError("The release index contains duplicate tags")
        tags.add(record["tag"])
        if "withdrawal" in record:
            decision = record["withdrawal"]
            if not isinstance(decision, dict) or decision.keys() != {"reason", "date"}:
                raise ValueError("Invalid withdrawal in benchmark release index")
            withdrawal_decision(decision["reason"], decision["date"])
    return records


def commit_release_index(repository, sha, records, message):
    contents = base64.b64encode((json.dumps(records, indent=2) + "\n").encode())
    body = {
        "branch": INDEX_BRANCH,
        "message": message,
        "sha": sha,
        "content": contents.decode("ascii"),
    }
    with TemporaryDirectory() as work:
        path = Path(work) / "index-update.json"
        path.write_text(json.dumps(body), encoding="utf-8")
        github(
            "api",
            "--method",
            "PUT",
            f"repos/{repository}/contents/{INDEX_FILE}",
            "--input",
            str(path),
        )


def withdrawal_decision(reason, day):
    if (
        not isinstance(reason, str)
        or not 1 <= len(reason) <= 500
        or reason != reason.strip()
        or reason.startswith("\ufeff")
        or reason.endswith("\ufeff")
        or re.search(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]", reason)
    ):
        raise ValueError("Provide a single-line withdrawal reason of 1 to 500 characters")
    try:
        canonical_day = date.fromisoformat(day).isoformat()
    except TypeError, ValueError:
        raise ValueError("Provide a valid withdrawal date in YYYY-MM-DD format") from None
    if day != canonical_day:
        raise ValueError("Provide a valid withdrawal date in YYYY-MM-DD format")
    return {"date": day, "reason": reason}


def withdraw_release(repository, tag, reason, day):
    if not RELEASE_TAG.fullmatch(tag):
        raise ValueError("Provide an exact benchmark release tag")
    decision = withdrawal_decision(reason.strip(" "), day)
    sha, records = read_release_index(repository)
    record = next((item for item in records if item["tag"] == tag), None)
    if record is None:
        raise ValueError(f"{tag} is not indexed")
    if "withdrawal" in record:
        if record["withdrawal"] != decision:
            raise ValueError(f"{tag} was already withdrawn with a different date or reason")
        return
    record["withdrawal"] = decision
    commit_release_index(repository, sha, records, f"Withdraw {tag} on {day}: {decision['reason']}")


def record_release(repository, tag, run, release):
    ensure_release_index(repository)
    sha, tags = read_release_index(repository)
    entry = {
        "tag": tag,
        "revision": run["head_sha"],
        "digest": published_assets(release)[SNAPSHOT],
    }
    indexed = next((item for item in tags if item["tag"] == tag), None)
    if indexed is not None:
        if any(indexed[key] != value for key, value in entry.items()):
            raise ValueError("The published snapshot differs from the committed release index")
        return
    commit_release_index(
        repository,
        sha,
        sorted([*tags, entry], key=lambda item: item["tag"]),
        f"Record published {tag}",
    )


def tag_commit(repository, tag):
    ref = repository_lookup(
        repository, "ref(qualifiedName:$value){target{__typename oid}}", f"refs/tags/{tag}"
    )
    if ref is None:
        return None
    obj = ref["target"]
    kind, sha = obj["__typename"].lower(), obj["oid"]
    while kind == "tag":
        obj = json.loads(github("api", f"repos/{repository}/git/tags/{sha}"))["object"]
        kind, sha = obj["type"], obj["sha"]
    if kind != "commit":
        raise ValueError("Release tag does not resolve to a commit")
    return sha


def verify_tag_if_present(repository, tag, revision):
    resolved = tag_commit(repository, tag)
    if resolved is not None and resolved != revision:
        raise ValueError("The existing release tag points to another revision")


def checkpoint_order(path):
    if path.name.endswith("-anchor-before"):
        return (0, 0)
    if path.name.endswith("-anchor-after"):
        return (2, 0)
    return (1, int(path.name.rsplit("-", 1)[-1]))


def restore_cycle_checkpoints(artifacts, attempt):
    prefix = f"benchmark-cycle-{attempt}-"
    stages = ("control", *(f"launch-{i}" for i in range(1, 7)), "manifest")
    checkpoints = [
        (stage, artifacts / (prefix + stage))
        for stage in stages
        if (artifacts / (prefix + stage)).is_dir()
    ]
    if checkpoints:
        destination = artifacts / "cycle"
        destination.mkdir(exist_ok=True)
        for file in (COHORT_FILE, GENERATOR_INVENTORY):
            source = checkpoints[-1][1] / file
            if source.is_file():
                shutil.copyfile(source, destination / file)
        for stage, checkpoint in checkpoints:
            if stage != "manifest" and (checkpoint / stage).is_dir():
                restore_launch(checkpoint / stage, destination / stage)


def restore_checkpoints(artifacts, attempt):
    restore_cycle_checkpoints(artifacts, attempt)
    for scenario in SCENARIOS:
        name = f"benchmark-{scenario}-{attempt}"
        destination = artifacts / name
        checkpoints = sorted(
            (
                path
                for path in artifacts.glob(f"{name}-*")
                if re.fullmatch(rf"{name}-(?:launch-[1-9]\d*|anchor-(?:before|after))", path.name)
            ),
            key=checkpoint_order,
        )
        if not checkpoints:
            continue
        destination.mkdir(exist_ok=True)
        for file in (COHORT_FILE, GENERATOR_INVENTORY):
            if not (destination / file).exists():
                shutil.copyfile(checkpoints[-1] / file, destination / file)
        for checkpoint in checkpoints:
            launch = checkpoint.name.removeprefix(f"{name}-")
            completed = destination / launch
            uploaded = checkpoint / launch
            restore_launch(uploaded, completed)


def restore_launch(uploaded, completed):
    if not completed.exists():
        shutil.move(uploaded, completed)
        return
    for path in uploaded.rglob("*"):
        if not path.is_file():
            continue
        part = completed / path.relative_to(uploaded)
        if not part.is_file() or sha256_file(part) != sha256_file(path):
            raise ValueError(f"Conflicting evidence for {completed.parent.name}/{completed.name}")


def main_sequence(revision):
    history = subprocess.check_output(
        ["git", "rev-list", "--first-parent", "origin/main"], text=True
    ).splitlines()
    if revision not in history:
        raise ValueError("Measured revision is outside the first-parent history of main")
    return len(history) - history.index(revision)


def evidence_artifacts(repository, run_id, attempt):
    artifact_lines = github(
        "api",
        "--paginate",
        f"repos/{repository}/actions/runs/{run_id}/artifacts",
        "--jq",
        ".artifacts[] | {name, expired} | @json",
    )
    names = "|".join(SCENARIOS)
    evidence_name = re.compile(
        rf"benchmark-(?:{names})-{attempt}(?:-launch-[1-9]\d*|-anchor-(?:before|after))?"
        rf"|benchmark-cycle-{attempt}-(?:control|launch-[1-6]|manifest)|benchmark-(?:bundles|driver)-{attempt}"
    )
    matching = [
        asset
        for line in artifact_lines.splitlines()
        if (asset := json.loads(line)) and evidence_name.fullmatch(asset["name"])
    ]
    if not matching or any(asset["expired"] for asset in matching):
        raise ValueError(
            f"No usable evidence remains for run {run_id}, attempt {attempt}. Artifacts expire after 30 days."
        )
    return matching


def require_complete_checkpoints(artifacts, run, attempt):
    prefix = f"benchmark-cycle-{attempt}-"
    if not completed_cycle_step(run) or not (
        run.get("target_contract_version", 0) in (3, 4, 5, 6) or any(artifacts.glob(prefix + "*"))
    ):
        return
    for stage in ("control", *(f"launch-{i}" for i in range(1, 7)), "manifest"):
        checkpoint = artifacts / (prefix + stage)
        required = [COHORT_FILE, GENERATOR_INVENTORY]
        if stage != "manifest":
            required.extend([f"{stage}/evidence.tar.gz", f"{stage}/evidence.tar.gz.sha256"])
        if any(not (checkpoint / file).is_file() for file in required):
            raise ValueError(
                f"Successful measurement is missing checkpoint {stage} in attempt {attempt}"
            )
    cohort = validate_checkpoint_manifests(artifacts, prefix)
    require_build_artifacts(artifacts, attempt, cohort.get("target_contract_version", 2))


def require_build_artifacts(artifacts, attempt, contract):
    if (
        contract >= 6
        and not (artifacts / f"benchmark-driver-{attempt}" / "generator.json").is_file()
    ):
        raise ValueError("Successful measurement is missing the JVM driver build manifest")
    if contract >= 3:
        for role in ("candidate", "control"):
            if not (artifacts / f"benchmark-bundles-{attempt}" / f"{role}.tar.gz").is_file():
                raise ValueError(f"Successful measurement is missing the {role} bundle")


def validate_checkpoint_manifests(artifacts, prefix):
    cohort = read_json(artifacts / (prefix + "manifest") / COHORT_FILE)
    if [row["launch"] for row in cohort["launches"]] != list(range(7)):
        raise ValueError("Successful measurement has an incomplete launch manifest")
    manifest = artifacts / (prefix + "manifest")
    inventory = sha256_file(manifest / GENERATOR_INVENTORY)
    for row in cohort["launches"]:
        stage = cycle_stage(row["launch"])
        checkpoint = artifacts / (prefix + stage)
        recorded = read_json(checkpoint / COHORT_FILE)
        identity = ("revision", "github_run_id", "github_run_attempt", "harness_revision")
        if (
            any(recorded.get(key) != cohort[key] for key in identity)
            or row not in recorded["launches"]
            or sha256_file(checkpoint / GENERATOR_INVENTORY) != inventory
        ):
            raise ValueError(f"{stage} checkpoint disagrees with the final manifest")
    return cohort


def prepare_release(artifacts, release, run, scoring, revision, attempt):
    require_complete_checkpoints(artifacts, run, attempt)
    restore_checkpoints(artifacts, attempt)
    build_snapshot(
        artifacts,
        release,
        run,
        scoring,
        publication_revision=revision,
        main_sequence=main_sequence(run["head_sha"])
        if any(
            read_json(manifest).get("harness_revision")
            for manifest in artifacts.glob("*/cohort.json")
        )
        else None,
    )
    snapshot = read_json(release / SNAPSHOT)
    if snapshot["schema"] == 2 and snapshot["harness_revision"] != measurement_revision(
        run["head_sha"]
    ):
        raise ValueError("The reported harness revision does not match the measured Git tree")


def publish(repository, run_id, attempt, policy_file, revision):
    run = run_attempt(repository, run_id, attempt)
    run["target_contract_version"] = measured_target_contract(run["head_sha"])
    tag = f"benchmark-{run_id}-{attempt}"
    existing = find_release(repository, tag)
    if existing is not None and not existing["draft"]:
        verify_published(repository, existing, run)
        record_release(repository, tag, run, existing)
        print(f"Already published {tag}")
        return
    require_immutable_releases(repository)
    verify_tag_if_present(repository, tag, run["head_sha"])
    if run["target_contract_version"] in (3, 4, 5, 6):
        run["outcomes"] = attempt_outcomes(repository, run_id, attempt)
    matching = evidence_artifacts(repository, run_id, attempt)
    scoring = read_json(policy_file) if policy_file.is_file() else None
    with TemporaryDirectory(prefix="benchmark-publication-") as directory:
        artifacts = Path(directory) / "artifacts"
        release = Path(directory) / "release"
        github(
            "run",
            "download",
            run_id,
            "--repo",
            repository,
            "--dir",
            str(artifacts),
            *(option for asset in matching for option in ("--pattern", asset["name"])),
        )
        prepare_release(artifacts, release, run, scoring, revision, attempt)
        if not read_json(release / SNAPSHOT).get("cycle"):
            raise ValueError("This attempt predates continuous benchmark version 1")
        if existing is None:
            github(
                "release",
                "create",
                tag,
                "--repo",
                repository,
                "--draft",
                "--target",
                run["head_sha"],
                "--latest=false",
                "--title",
                f"Benchmark run {run_id}, attempt {attempt}",
                "--notes",
                f"Measured revision: {run['head_sha']}\n\n"
                f"Source: https://github.com/{repository}/actions/runs/{run_id}/attempts/{attempt}",
            )
        files = sorted(release.iterdir())
        expected = {asset.name: f"sha256:{sha256_file(asset)}" for asset in files}
        for asset in (existing or {}).get("assets", []):
            if asset["name"] not in expected:
                github(
                    "api", "--method", "DELETE", f"repos/{repository}/releases/assets/{asset['id']}"
                )
        for asset in files:
            github("release", "upload", tag, str(asset), "--repo", repository, "--clobber")
        draft = find_release(repository, tag)
        if draft is None or not draft["draft"] or published_assets(draft) != expected:
            raise ValueError("Uploaded evidence digests do not match the local snapshot")
        github(
            "release",
            "edit",
            tag,
            "--repo",
            repository,
            "--target",
            run["head_sha"],
            "--draft=false",
            "--latest=false",
        )
        published = find_release(repository, tag)
        verify_published(repository, published, run)
        record_release(repository, tag, run, published)
        print(f"Published {tag}")


def main(environment, operation="publish"):
    if (environment.get("GITHUB_EVENT_NAME"), environment.get("GITHUB_REF")) != (
        "workflow_dispatch",
        "refs/heads/develop",
    ):
        raise ValueError(f"Dispatch {operation} manually from develop")
    if operation == "check-access":
        check_publication_access(environment["GITHUB_REPOSITORY"])
        return
    if operation == "withdraw":
        withdraw_release(
            environment["GITHUB_REPOSITORY"],
            environment["BENCHMARK_RELEASE_TAG"],
            environment["BENCHMARK_WITHDRAWAL_REASON"],
            environment["BENCHMARK_WITHDRAWAL_DATE"],
        )
        return
    publish(
        environment["GITHUB_REPOSITORY"],
        environment["BENCHMARK_RUN_ID"],
        environment["BENCHMARK_RUN_ATTEMPT"],
        Path("site/scoring.json"),
        environment["GITHUB_SHA"],
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "operation", choices=("publish", "withdraw", "check-access"), default="publish", nargs="?"
    )
    main(os.environ, parser.parse_args().operation)
