"""Publish reviewed Actions evidence as one GitHub Release."""

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from harness.benchmark_identity import measurement_revision
from harness.benchmark_run import completed_attempt, github
from harness.publication import SNAPSHOT, build_snapshot
from harness.runtime import read_json, sha256_file
from harness.verify import SCENARIOS

INDEX_BRANCH = "benchmark-release-index"
INDEX_FILE = "benchmark-releases.json"


def run_attempt(repository, run_id, attempt):
    return completed_attempt(repository, run_id, attempt, request=github)


def find_release(repository, tag):
    lines = github(
        "api",
        "--paginate",
        f"repos/{repository}/releases",
        "--jq",
        ".[] | {tag_name, draft, immutable, assets: [.assets[] | {name, id, digest, state}]} | @json",
    )
    releases = map(json.loads, lines.splitlines())
    return next((release for release in releases if release["tag_name"] == tag), None)


def published_assets(release):
    return {
        asset["name"]: asset["digest"]
        for asset in release["assets"]
        if asset["state"] == "uploaded"
    }


def verify_published(repository, release, run):
    if not release or release["immutable"] is not True:
        raise ValueError("The published benchmark release is not immutable")
    revision = github("api", f"repos/{repository}/commits/{release['tag_name']}", "--jq", ".sha")
    if revision.strip().decode("ascii") != run["head_sha"]:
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
    expected = {
        result["asset"]: f"sha256:{result['sha256']}"
        for scenario in snapshot["scenarios"].values()
        if scenario
        for result in (*scenario["adapters"].values(), *(scenario.get("anchor") or {}).values())
        if "asset" in result
    }
    expected[SNAPSHOT] = "sha256:" + hashlib.sha256(contents).hexdigest()
    if published_assets(release) != expected:
        raise ValueError("The published release does not match its evidence digests")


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


def record_release(repository, tag, run, release):
    ensure_release_index(repository)
    endpoint = f"repos/{repository}/contents/{INDEX_FILE}"
    current = json.loads(github("api", f"{endpoint}?ref={INDEX_BRANCH}"))
    tags = json.loads(base64.b64decode(current["content"]))
    entry = {
        "tag": tag,
        "revision": run["head_sha"],
        "digest": published_assets(release)[SNAPSHOT],
    }
    indexed = next((item for item in tags if item["tag"] == tag), None)
    if indexed is not None:
        if indexed != entry:
            raise ValueError("The published snapshot differs from the committed release index")
        return
    contents = base64.b64encode(
        (json.dumps(sorted([*tags, entry], key=lambda item: item["tag"]), indent=2) + "\n").encode()
    )
    github(
        "api",
        "--method",
        "PUT",
        endpoint,
        "-f",
        f"branch={INDEX_BRANCH}",
        "-f",
        f"message=Record published {tag}",
        "-f",
        f"sha={current['sha']}",
        "-f",
        f"content={contents.decode('ascii')}",
    )


def verify_tag_if_present(repository, tag, revision):
    refs = json.loads(github("api", f"repos/{repository}/git/matching-refs/tags/{tag}"))
    if any(ref["ref"] == f"refs/tags/{tag}" for ref in refs):
        resolved = github("api", f"repos/{repository}/commits/{tag}", "--jq", ".sha")
        if resolved.strip().decode("ascii") != revision:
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
        for file in ("cohort.json", "generator-host.json"):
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
        for file in ("cohort.json", "generator-host.json"):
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
        rf"|benchmark-cycle-{attempt}-(?:control|launch-[1-6]|manifest)"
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


def prepare_release(artifacts, release, run, scoring, revision, attempt):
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
    tag = f"benchmark-{run_id}-{attempt}"
    existing = find_release(repository, tag)
    if existing is not None and not existing["draft"]:
        verify_published(repository, existing, run)
        record_release(repository, tag, run, existing)
        print(f"Already published {tag}")
        return
    settings = json.loads(github("api", f"repos/{repository}/immutable-releases"))
    if settings.get("enabled") is not True:
        raise ValueError("Enable immutable releases before publishing benchmark results")
    verify_tag_if_present(repository, tag, run["head_sha"])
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


def main(environment):
    if (environment.get("GITHUB_EVENT_NAME"), environment.get("GITHUB_REF")) != (
        "workflow_dispatch",
        "refs/heads/develop",
    ):
        raise ValueError("Dispatch publication manually from develop")
    publish(
        environment["GITHUB_REPOSITORY"],
        environment["BENCHMARK_RUN_ID"],
        environment["BENCHMARK_RUN_ATTEMPT"],
        Path("site/scoring.json"),
        environment["GITHUB_SHA"],
    )


if __name__ == "__main__":
    main(os.environ)
