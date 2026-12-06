#!/usr/bin/python3
"""Refresh the two dedicated benchmark directories as the restricted SSH user."""

import re
import subprocess
import sys
from pathlib import Path

CHECKOUT = Path("/opt/fair-benchmarks")
WORKSPACE = Path("/home/benchmark/.local/state/fair-benchmarks")
CONFIG = Path("/etc/fair-benchmarks")


TOOLS = Path("/opt/fair-benchmarks-tools")


def installation_manifest(checkout, tools):
    return subprocess.check_output(
        [
            "sha256sum",
            tools / "strace/usr/bin/strace",
            ".python-version",
            "harness/automation.py",
            "harness/target_updates.py",
            ".github/scripts/bootstrap-benchmark-target.sh",
            ".github/scripts/prepare-benchmark-target.py",
            ".github/scripts/install-benchmark-route.sh",
        ],
        cwd=checkout,
    )


def prepare(revision, repository, checkout, workspace):
    if not re.fullmatch(r"[a-f0-9]{40}", revision) or not re.fullmatch(
        r"[\w.-]+/[\w.-]+", repository, re.ASCII
    ):
        raise ValueError("Expected a repository and exact reviewed revision")
    if any(path.resolve(strict=True) != path for path in (workspace, checkout, checkout / ".git")):
        raise ValueError("Expected dedicated checkout and workspace directories")
    # Reject nested mount points, including bind mounts on the same filesystem.
    for mount in Path("/proc/self/mountinfo").read_text().splitlines():
        target = Path(mount.split()[4].replace(r"\040", " "))
        if target.is_relative_to(workspace) or target.is_relative_to(checkout):
            raise ValueError("The dedicated benchmark directories must not contain mounts")
    git = ["git", "-C", checkout, "-c", "core.hooksPath=/dev/null"]
    top = subprocess.check_output([*git, "rev-parse", "--show-toplevel"], text=True).strip()
    if (
        Path(top) != checkout
        or checkout.is_relative_to(workspace)
        or workspace.is_relative_to(checkout)
    ):
        raise ValueError("Expected separate dedicated checkout and workspace directories")
    subprocess.run(
        [
            *git,
            "fetch",
            "--quiet",
            "--no-tags",
            "--depth=1",
            f"https://github.com/{repository}.git",
            revision,
        ],
        check=True,
    )
    subprocess.run([*git, "checkout", "--quiet", "--detach", "--force", revision], check=True)
    subprocess.run([*git, "clean", "-ffdxq"], check=True)
    head = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
    if head != revision or subprocess.check_output([*git, "status", "--porcelain"]):
        raise ValueError("Could not establish a clean checkout of the reviewed revision")
    subprocess.run(["find", "-P", workspace, "-xdev", "-mindepth", "1", "-delete"], check=True)
    return head


if __name__ == "__main__":
    if sys.argv[1:] == ["--installation-manifest"]:
        sys.stdout.buffer.write(installation_manifest(CHECKOUT, TOOLS))
        sys.exit(0)
    if len(sys.argv) != 2:
        sys.exit("Provide one reviewed commit")
    head = prepare(sys.argv[1], (CONFIG / "repository").read_text().strip(), CHECKOUT, WORKSPACE)
    # Bootstrap-managed tools and the installed routing rule must match this checkout.
    if installation_manifest(CHECKOUT, TOOLS) != (CONFIG / "installation.sha256").read_bytes():
        sys.exit(
            "Installed target tools differ from the reviewed checkout; re-bootstrap the target"
        )
    print(head)
