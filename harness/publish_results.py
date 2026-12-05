"""Publish reviewed Actions evidence as one GitHub Release."""

import base64
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from harness.publication import SNAPSHOT, build_snapshot
from harness.runtime import read_json, sha256_file
from harness.verify import SCENARIOS

INDEX_BRANCH = "benchmark-release-index"
INDEX_FILE = "benchmark-releases.json"


def github(*arguments):
    return subprocess.check_output(["gh", *arguments])


def run_attempt(repository, run_id, attempt):
    if any(not re.fullmatch(r"[1-9]\d*", value, re.ASCII) for value in (run_id, attempt)):
        raise ValueError("Provide numeric run ID and attempt")
    run = json.loads(github("api", f"repos/{repository}/actions/runs/{run_id}/attempts/{attempt}"))
    if (
        str(run["id"]) != run_id
        or str(run["run_attempt"]) != attempt
        or run["path"] != ".github/workflows/benchmark.yml"
        or run["event"] != "workflow_dispatch"
        or run["head_branch"] != "main"
        or run["head_repository"]["full_name"] != repository
        or run["status"] != "completed"
        or not re.fullmatch(r"[0-9a-f]{40}", run["head_sha"])
    ):
        raise ValueError("Select a completed attempt of the Benchmark workflow on main")
    return run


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
    if (
        snapshot["schema"],
        snapshot["run_id"],
        snapshot["attempt"],
        snapshot["revision"],
    ) != (1, run["id"], run["run_attempt"], run["head_sha"]):
        raise ValueError("The published snapshot does not match the benchmark run")
    expected = {
        result["asset"]: f"sha256:{result['sha256']}"
        for scenario in snapshot["scenarios"].values()
        if scenario
        for result in scenario["adapters"].values()
        if "asset" in result
    }
    expected[SNAPSHOT] = "sha256:" + hashlib.sha256(contents).hexdigest()
    if published_assets(release) != expected:
        raise ValueError("The published release does not match its evidence digests")


def record_release(repository, tag, run, release):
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
    artifact_lines = github(
        "api",
        "--paginate",
        f"repos/{repository}/actions/runs/{run_id}/artifacts",
        "--jq",
        ".artifacts[] | {name, expired} | @json",
    )
    evidence_names = {f"benchmark-{scenario}-{attempt}" for scenario in SCENARIOS}
    matching = [
        asset
        for line in artifact_lines.splitlines()
        if (asset := json.loads(line)) and asset["name"] in evidence_names
    ]
    if not matching or any(asset["expired"] for asset in matching):
        raise ValueError(
            f"No usable evidence remains for run {run_id}, attempt {attempt}. Artifacts expire after 30 days."
        )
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
        build_snapshot(artifacts, release, run, scoring, publication_revision=revision)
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
