"""Stage immutable generator inputs on the Actions runner and replay them across launches."""

import os
import shutil
from argparse import Namespace
from pathlib import Path
from random import Random

from harness.automation import install_java
from harness.corpus import fixed_seed
from harness.measure import build_gatling, generator_java, websocket_endpoint
from harness.peak import (
    MessageWindows,
    PreparedWindow,
    ZrkWindows,
    prepare_window,
    record_window_input,
    timestamp,
)
from harness.runtime import read_json, sha256_file, write_hash_manifest, write_json
from harness.verify import SCENARIOS
from harness.zrk_build import build_zrk, checked_zrk

STAGING_ORIGIN = "http://benchmark.invalid"  # NOSONAR(S5332) inert replay placeholder
PROBE_LAUNCHES = (2, 5)
CANDIDATE_LAUNCHES = 6


def cycle_order(seed, launch):
    order = sorted(SCENARIOS)
    Random(f"{seed}/{launch}").shuffle(order)
    return order


def window_plan(profile, launch, position):
    warmup = profile["warmup_seconds"] if position == 0 else profile["later_warmup_seconds"]
    windows = [
        ("warmup-1", 5 if launch == 0 else warmup, False),
        ("measurement-1", 5 if launch == 0 else 10, False),
    ]
    if launch in PROBE_LAUNCHES:
        windows.extend((("warmup-probe-1", 5, True), ("probe-1", 10, True)))
    return windows


def gatling_command_prefix(directory, java_home):
    environment = {**os.environ, "PILOT_JAVA_HOME": str(java_home)}
    directory.mkdir(parents=True, exist_ok=True)
    metadata = directory / "generator.json"
    classes = directory / "build/gatling/classes"
    if metadata.is_file():
        record = read_json(metadata)
        repository = Path.home() / ".m2/repository"
        jars = [repository / jar for jar in record["jars"]]
        files = {
            f.relative_to(classes).as_posix(): sha256_file(f)
            for f in classes.rglob("*")
            if f.is_file()
        }
        if (
            files == record["classes"]
            and files
            and all(
                path.is_file() and sha256_file(path) == digest
                for path, digest in zip(jars, record["jars"].values(), strict=True)
            )
        ):
            java, _ = generator_java(environment)
            return [str(java), *record["flags"], os.pathsep.join(map(str, (classes, *jars)))]
        # Recompile from source when the restored class tree or dependency cache is incomplete.
        shutil.rmtree(directory / "build", ignore_errors=True)
    command = list(map(str, build_gatling(environment, directory, directory)))
    jars = list(map(Path, command[-1].split(os.pathsep)[1:]))
    write_json(
        metadata,
        {
            "flags": command[1:-1],
            "classes": {
                f.relative_to(classes).as_posix(): sha256_file(f)
                for f in classes.rglob("*")
                if f.is_file()
            },
            "jars": {
                str(path.relative_to(Path.home() / ".m2/repository")): sha256_file(path)
                for path in jars
            },
        },
    )
    return command


def cycle_tools(runner):
    tools = runner / "benchmark-tools"
    binary = tools / "zrk/zrk"
    if not binary.is_file():
        build_zrk(binary.parent)
    checked_zrk(binary)
    java = install_java(tools / "temurin-27")
    return {"zrk": str(binary), "gatling": gatling_command_prefix(tools / "gatling", java)}


def stage_key(scenario, name, seconds):
    return f"{scenario}/{name}-{seconds}s"


def driver_for(scenario, profile, seed, tools, workspace, *, staged, doubled):
    config = Namespace(
        scenario=scenario,
        fixture_rate=None,
        **{k: v for k, v in profile.items() if k != "fixture_rate"},
    )
    config.fixture_rate = profile.get("fixture_rate")
    if scenario in ("webhook", "websocket"):
        driver = MessageWindows(config, workspace, seed=seed, gatling=tools["gatling"])
    else:
        driver = ZrkWindows(config, workspace, seed=seed, staged=staged, executable=tools["zrk"])
    return driver.doubled_load() if doubled else driver


def stage_inputs(runner, profiles, identity):
    started = timestamp()
    root = runner / "benchmark-stage"
    root.mkdir(mode=0o700)
    tools = cycle_tools(runner)
    seeds = {scenario: fixed_seed(scenario) for scenario in SCENARIOS}
    order_seed = fixed_seed("order")
    variants = set()
    for launch in range(CANDIDATE_LAUNCHES + 1):
        for position, scenario in enumerate(cycle_order(order_seed, launch)):
            variants.update(
                (scenario, *spec) for spec in window_plan(profiles[scenario], launch, position)
            )
    for scenario, name, seconds, doubled in sorted(variants):
        workspace = root / stage_key(scenario, name, seconds)
        evidence = workspace / "evidence"
        evidence.mkdir(parents=True)
        driver = driver_for(
            scenario,
            profiles[scenario],
            seeds[scenario],
            tools,
            workspace,
            staged=False,
            doubled=doubled,
        )
        path = evidence / name
        prepared = prepare_window(driver, STAGING_ORIGIN, path, seconds)
        write_json(workspace / "command.json", list(map(str, prepared.command)))
        write_hash_manifest(
            path / "staged-inputs.sha256", path, (f for f in path.rglob("*") if f.is_file())
        )
    write_json(
        root / "stage.json",
        {
            "identity": identity,
            "profiles": profiles,
            "seeds": seeds,
            "order_seed": order_seed,
            "tools": tools,
            "phase": {"start": started, "end": timestamp()},
        },
    )


class StagedInputs:
    def __init__(self, root, record):
        self.root = root
        self.record = record
        self.drivers = {}

    def prepare(self, endpoint, destination, scenario, spec):
        name, seconds, doubled = spec
        key = stage_key(scenario, name, seconds)
        workspace = self.root / key
        source = workspace / "evidence" / name
        if key not in self.drivers:
            self.drivers[key] = driver_for(
                scenario,
                self.record["profiles"][scenario],
                self.record["seeds"][scenario],
                self.record["tools"],
                workspace,
                staged=True,
                doubled=doubled,
            )
        path = destination / name
        shutil.copytree(source, path, copy_function=os.link)
        command = [
            arg.replace(str(source), str(path))
            .replace(STAGING_ORIGIN, endpoint)
            .replace(websocket_endpoint(STAGING_ORIGIN), websocket_endpoint(endpoint))
            for arg in read_json(workspace / "command.json")
        ]
        # Keep the stage's immutable input.json intact when writing the launch replay command.
        (path / "input.json").unlink()
        record_window_input(path, command, read_json(source / "input.json")["seed"], endpoint)
        return self.drivers[key], PreparedWindow(path, seconds, command)

    def release(self, scenario, prepared):
        """Keep replay hashes in each archive; discard redundant copies of staged corpus data."""
        path = prepared.path
        source = (
            self.root / stage_key(scenario, path.name, prepared.seconds) / "evidence" / path.name
        )
        for original in source.rglob("*"):
            if original.is_file() and original.suffix in {".tsv", ".txt"}:
                copy = path / original.relative_to(source)
                if copy.is_file() and copy.samefile(original):
                    copy.unlink()
