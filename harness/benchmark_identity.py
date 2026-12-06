"""Reproduce the measurement digest using only data from the measured Git tree."""

import ast
import hashlib
import json
import subprocess
from functools import lru_cache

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


@lru_cache(maxsize=8)
def measured_gatling_sources(revision, *, root=ROOT):
    prefix = "harness/gatling/"
    paths = (
        subprocess.check_output(
            [
                "git",
                "ls-tree",
                "-r",
                "-z",
                "--name-only",
                revision,
                "--",
                prefix + "pom.xml",
                prefix + "src",
            ],
            cwd=root,
        )
        .decode()
        .split("\0")
    )
    return {
        path.removeprefix(prefix): hashlib.sha256(
            subprocess.check_output(["git", "show", f"{revision}:{path}"], cwd=root)
        ).hexdigest()
        for path in paths
        if path
    }


def measured_zrk_pins(revision, *, root=ROOT):
    """Read the recorded release inputs as data, without importing measured code."""

    def blob(path):
        return subprocess.check_output(["git", "show", f"{revision}:{path}"], cwd=root)

    def constants(path, names):
        return {
            node.targets[0].id: ast.literal_eval(node.value)
            for node in ast.parse(blob(path)).body
            if isinstance(node, ast.Assign)
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id in names
        }

    fields = {
        "ZRK_REVISION": "revision",
        "ZRK_SOURCE": "source",
        "ZIG_VERSION": "zig_version",
        "ZIG_SHA256": "zig_archive_sha256",
        "DEPENDENCY_MANIFEST_SHA256": "dependency_manifest_sha256",
        "TARGET": "target",
        "OPTIMIZATION": "optimization",
    }
    values = constants("harness/zrk_build.py", {*fields, "BINARY_SHA256"})
    pins = {field: values[name] for name, field in fields.items()}
    if "BINARY_SHA256" in values:  # Older builders recorded the compiled hash without fixing it.
        pins["binary_sha256"] = values["BINARY_SHA256"]
    version = constants("harness/measure.py", {"ZRK_VERSION"})["ZRK_VERSION"]
    return {
        **pins,
        "zrk": f"zrk {version}",
        "strip": True,
        "patch_sha256": hashlib.sha256(
            blob("harness/third_party/zrk/closed-window.patch")
        ).hexdigest(),
    }


def measured_target_contract(revision, *, root=ROOT):
    path = "harness/target_contract.py"
    if not subprocess.check_output(["git", "ls-tree", revision, "--", path], cwd=root):
        return None
    source = subprocess.check_output(["git", "show", f"{revision}:{path}"], cwd=root)
    versions = [
        ast.literal_eval(node.value)
        for node in ast.parse(source).body
        if isinstance(node, ast.Assign)
        and any(
            isinstance(name, ast.Name) and name.id == "TARGET_CONTRACT_VERSION"
            for name in node.targets
        )
    ]
    if len(versions) != 1 or type(versions[0]) is not int or versions[0] not in {1, 2, 3, 4, 5, 6}:
        raise ValueError("Unrecognized target contract in the measured Git tree")
    return versions[0]


def measurement_revision(revision, *, root=ROOT):
    inputs, excluded = measured_policy(revision, root)
    entries = subprocess.check_output(
        ["git", "ls-tree", "-r", "-z", revision, "--", *inputs], cwd=root
    )
    digest = hashlib.sha256()
    for entry in entries.split(b"\0"):
        if entry:
            name = entry.split(b"\t", 1)[1].decode()
            if name not in excluded:
                digest.update(entry + b"\0")
    return digest.hexdigest()
