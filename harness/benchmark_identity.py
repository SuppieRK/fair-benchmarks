"""Reproduce the measurement digest using only data from the measured Git tree."""

import ast
import hashlib
import json
import subprocess

from harness.runtime import ROOT

MANIFEST = "harness/measurement-inputs.json"


def measured_policy(revision, root):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=root)

    if git("ls-tree", revision, "--", MANIFEST):
        policy = json.loads(git("show", f"{revision}:{MANIFEST}"))
        return policy["inputs"], set(policy["excluded"])
    # Schema-2 attempts predating the manifest declared literal path lists in Python.
    source = git("show", f"{revision}:harness/benchmark_identity.py")
    names = {"HOSTING_MODULES", "PUBLICATION_MODULES", "SHARED_INPUTS"}
    values = {
        node.targets[0].id: ast.literal_eval(node.value)
        for node in ast.parse(source).body
        if isinstance(node, ast.Assign)
        and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id in names
    }
    return ["harness", *values["SHARED_INPUTS"]], set(values["HOSTING_MODULES"]) | set(
        values["PUBLICATION_MODULES"]
    )


def measurement_revision(revision, *, root=ROOT):
    inputs, excluded = measured_policy(revision, root)
    entries = subprocess.check_output(
        ["git", "ls-tree", "-r", "-z", revision, "--", *inputs], cwd=root
    )
    digest = hashlib.sha256()
    for entry in entries.split(b"\0"):
        if entry:
            name = entry.split(b"\t", 1)[1].decode()
            if not name.startswith("harness/hosting/") and name not in excluded:
                digest.update(entry + b"\0")
    return digest.hexdigest()
