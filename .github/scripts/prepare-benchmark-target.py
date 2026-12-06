#!/usr/bin/python3 -I
"""Materialize a reviewed revision without trusting the previous working tree."""

import hashlib
import os
import re
import runpy
import stat
import subprocess
import sys
import tempfile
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
            "harness/tracer_install.py",
            "harness/download_asset.py",
            "harness/target_updates.py",
            ".github/scripts/bootstrap-benchmark-target.sh",
            ".github/scripts/prepare-benchmark-target.py",
            ".github/scripts/install-benchmark-route.sh",
        ],
        cwd=checkout,
    )


def source_url(repository):
    return f"https://github.com/{repository}.git"


def git(root, *args):
    return subprocess.check_output(
        ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", *args],
        cwd=root,
        env={
            "PATH": "/usr/bin:/bin",
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        },
    )


def verify_blob(path, mode, digest):
    permissions = path.lstat().st_mode
    if stat.S_ISLNK(permissions):
        actual_mode, contents = b"120000", os.fsencode(os.readlink(path))
    elif stat.S_ISREG(permissions):
        actual_mode = b"100755" if permissions & stat.S_IXUSR else b"100644"
        contents = path.read_bytes()
    else:
        raise ValueError("Invalid reviewed tree member")
    algorithm = "sha256" if len(digest) == 64 else "sha1"
    actual = hashlib.new(algorithm, b"blob %d\0" % len(contents) + contents, usedforsecurity=False)
    if actual_mode != mode or actual.hexdigest().encode() != digest:
        raise ValueError("Working tree differs from reviewed commit")


def verify_tree(checkout, revision):
    if git(checkout, "rev-parse", "HEAD").decode().strip() != revision:
        raise ValueError("Unexpected target revision")
    entries = git(checkout, "ls-files", "-v", "-z", "--cached").split(b"\0")
    if any(entry and not entry.startswith(b"H ") for entry in entries):
        raise ValueError("The target index must include all tracked files without ignore flags")
    expected = set()
    for entry in git(checkout, "ls-tree", "-rz", revision).split(b"\0"):
        if not entry:
            continue
        attributes, name = entry.split(b"\t", 1)
        mode, _, digest = attributes.split()
        path = checkout / os.fsdecode(name)
        verify_blob(path, mode, digest)
        expected.add(path)
    actual_files = {
        file
        for file in checkout.rglob("*")
        if file.relative_to(checkout).parts[0] != ".git"
        and (file.is_symlink() or not file.is_dir())
    }
    if expected != actual_files:
        raise ValueError("Unexpected files in reviewed tree")


def prepare(revision, repository, checkout, workspace, *, verify_installation=None):
    if not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", revision) or not re.fullmatch(
        r"[\w.-]+/[\w.-]+", repository, re.ASCII
    ):
        raise ValueError("Expected a repository and exact reviewed revision")
    roots = (workspace, checkout)
    if any(p.resolve(strict=True) != p for p in roots) or any(
        p.is_relative_to(q) for p, q in (roots, roots[::-1])
    ):
        raise ValueError("Expected separate dedicated checkout and workspace directories")
    for mount in Path("/proc/self/mountinfo").read_text().splitlines():
        target = Path(mount.split()[4].replace(r"\040", " "))
        if any(target.is_relative_to(p) for p in roots):
            raise ValueError("The dedicated benchmark directories must not contain mounts")
    with tempfile.TemporaryDirectory(dir=checkout.parent) as temp:
        fresh = Path(temp) / "checkout"
        fresh.mkdir()
        git(
            fresh,
            "init",
            "--quiet",
            "--object-format=" + ("sha256" if len(revision) == 64 else "sha1"),
        )
        git(fresh, "fetch", "--quiet", "--no-tags", "--depth=1", source_url(repository), revision)
        git(fresh, "checkout", "--quiet", "--detach", revision)
        verify_tree(fresh, revision)
        if verify_installation:
            verify_installation(fresh)
        previous = checkout.rename(Path(temp) / "previous")
        try:
            fresh.rename(checkout)
        except OSError:
            previous.rename(checkout)
            raise
    subprocess.run(["find", "-P", workspace, "-xdev", "-mindepth", "1", "-delete"], check=True)
    return revision


def verify_installation(tree):
    if installation_manifest(tree, TOOLS) != (CONFIG / "installation.sha256").read_bytes():
        raise ValueError("Installed tools differ from reviewed checkout; re-bootstrap target")


def verify_worker(checkout, revision):
    verify_tree(checkout, revision)
    # Inspect the host's /proc before the launcher mounts the worker's private procfs.
    subprocess.run(
        [TOOLS / "python", "-IB", checkout / "harness/target_updates.py", "check"], check=True
    )


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--external-worker":
        checkout = Path.cwd()
        verify_tree(checkout, sys.argv[2])
        os.environ["BENCHMARK_VERIFIED_REVISION"] = sys.argv[2]
        sys.path.insert(0, str(checkout))
        runpy.run_module("harness.target_worker", run_name="__main__")
    elif sys.argv[1:] == ["--installation-manifest"]:
        sys.stdout.buffer.write(installation_manifest(CHECKOUT, TOOLS))
    elif sys.argv[1:] == ["--verify"]:
        verify_worker(CHECKOUT, (CONFIG / "ready").read_text().strip())
    elif len(sys.argv) == 2:
        head = prepare(
            sys.argv[1],
            (CONFIG / "repository").read_text().strip(),
            CHECKOUT,
            WORKSPACE,
            verify_installation=verify_installation,
        )
        (CONFIG / "ready").write_text(head + "\n")
        print(head)
    else:
        sys.exit("Provide one reviewed commit")
