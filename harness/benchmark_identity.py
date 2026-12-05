"""Identify the code that defines a timed benchmark, independent of hosting."""

import hashlib
import subprocess

from harness.runtime import ROOT

HOSTING_MODULES = {
    "harness/benchmark_handoff.py",
    "harness/benchmark_hosting.py",
    "harness/benchmark_run.py",
    "harness/remote_target.py",
    "harness/scaleway_lifecycle.py",
    "harness/scaleway_target.py",
    "harness/target_worker.py",
}
PUBLICATION_MODULES = {
    "harness/evidence_audit.py",
    "harness/publication.py",
    "harness/publish_results.py",
    "harness/scoring.py",
}
SHARED_INPUTS = (".python-version", "requirements-test.txt", "java/common", "java/pom.xml")


def measurement_revision(revision, *, root=ROOT):
    """Hash tracked measurement inputs from the measured commit, never the worktree."""
    entries = subprocess.check_output(
        ["git", "ls-tree", "-r", "-z", revision, "--", "harness", *SHARED_INPUTS], cwd=root
    )
    digest = hashlib.sha256()
    for entry in entries.split(b"\0"):
        if not entry:
            continue
        _, path = entry.split(b"\t", 1)
        name = path.decode()
        if name.startswith("harness/hosting/") or name in HOSTING_MODULES | PUBLICATION_MODULES:
            continue
        digest.update(entry + b"\0")
    return digest.hexdigest()
