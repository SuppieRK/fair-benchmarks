"""Publish reviewed Actions evidence as one GitHub Release."""

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from harness.publication import build_snapshot
from harness.runtime import read_json, sha256_file


def github(*arguments):
    return subprocess.check_output(["gh", *arguments], text=True)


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
        ".[] | {tag_name, draft, assets: [.assets[] | {name, id, digest, state}]} | @json",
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
    manifest = next(
        (asset for asset in release["assets"] if asset["name"] == "snapshot.json"), None
    )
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
    expected["snapshot.json"] = "sha256:" + hashlib.sha256(contents.encode()).hexdigest()
    if published_assets(release) != expected:
        raise ValueError("The published release does not match its evidence digests")


def publish(repository, run_id, attempt, policy_file, revision):
    run = run_attempt(repository, run_id, attempt)
    tag = f"benchmark-{run_id}-{attempt}"
    existing = find_release(repository, tag)
    if existing is not None and not existing["draft"]:
        verify_published(repository, existing, run)
        print(f"Already published {tag}")
        return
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
            "--pattern",
            f"benchmark-*-{attempt}",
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
                "--latest=false",
                "--title",
                f"Benchmark run {run_id}, attempt {attempt}",
                "--notes",
                f"Measured revision: {run['head_sha']}\n\n"
                f"Source: https://github.com/{repository}/actions/runs/{run_id}/attempts/{attempt}",
            )
        for asset in sorted(release.iterdir()):
            github("release", "upload", tag, str(asset), "--repo", repository, "--clobber")
        draft = find_release(repository, tag)
        expected = {asset.name: f"sha256:{sha256_file(asset)}" for asset in release.iterdir()}
        if draft is None or not draft["draft"] or published_assets(draft) != expected:
            raise ValueError("Uploaded evidence digests do not match the local snapshot")
        print(
            github("release", "edit", tag, "--repo", repository, "--draft=false", "--latest=false")
        )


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
