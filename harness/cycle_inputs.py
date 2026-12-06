"""Stage immutable generator inputs on the Actions runner and replay them across launches."""

import hashlib
import os
import shutil
from argparse import Namespace
from math import ceil
from pathlib import Path
from random import Random

from harness.automation import install_java
from harness.corpus import EVENTS, FILES, ROOMS, WEBHOOK, fixed_seed
from harness.measure import build_gatling, gatling_prefix, generator_java, websocket_endpoint
from harness.peak import (
    MessageWindows,
    PreparedWindow,
    ZrkWindows,
    prepare_window,
    record_window_input,
    timestamp,
)
from harness.peak_http import shard_sizes
from harness.runtime import ROOT, read_json, sha256_file, write_hash_manifest, write_json
from harness.verify import SCENARIOS
from harness.zrk_build import build_zrk, checked_zrk

STAGING_ORIGIN = "http://benchmark.invalid"  # NOSONAR(S5332) inert replay placeholder
GENERATOR_METADATA = "generator.json"
WINDOW_INPUT = "input.json"
PROBE_LAUNCHES = (2, 5)
CANDIDATE_LAUNCHES = 6
# 640 uploads/s at the shared 87,552-byte mean already exceeds 400 Mbit/s.
# These are preparation capacities. The closed-loop drivers reject exhausted inputs.
FIXTURE_RATES = {"upload": 640, "json": 9600, "webhook": 8000, "websocket": 8000}


def cycle_fixture_rate(scenario, profile):
    return profile.get("fixture_rate", FIXTURE_RATES.get(scenario, 1))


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


def staged_bytes(scenario, profile, seconds, doubled):
    nominal = cycle_fixture_rate(scenario, profile) * seconds
    if scenario in ("json", "upload"):
        connections = profile["concurrency"] * (2 if doubled else 1)
        workers = min(profile["concurrency"], len(profile["load_cpus"]), 64)
        sizes = shard_sizes(
            nominal, connections, workers, profile.get("fixture_rows_per_connection", 0)
        )
        if scenario == "upload":
            # Round each shard to full 128-row corpus blocks plus the sentinel.
            return sum(ceil(count / 128) * 129 for count in sizes) * (
                sum(FILES) // len(FILES) + 8192
            )
        return sum(sizes) * (max(EVENTS) + 1024)
    if scenario in ("webhook", "websocket"):
        sizes = WEBHOOK if scenario == "webhook" else ROOMS
        return (nominal + 128) * (max(sizes) + 1024)
    # Catalog's two query sets and the 129 download files have fixed sizes.
    return 32 * 1024**2 if scenario in ("catalog", "download") else 0


def check_fixture_disk(runner, profiles):
    required = 0
    for scenario, profile in profiles.items():
        # Include every possible shuffled workload position before reserving the VM.
        variants = {
            spec
            for launch in (0, 1, 2)
            for position in (0, 1)
            for spec in window_plan(profile, launch, position)
        }
        required += sum(
            staged_bytes(scenario, profile, seconds, doubled) for _, seconds, doubled in variants
        )
    available = shutil.disk_usage(runner).free
    if available < required:
        raise ValueError(
            f"Insufficient fixture disk on the load runner: {required} bytes required, {available} available"
        )


def gatling_command_prefix(directory, java_home):
    environment = {**os.environ, "PILOT_JAVA_HOME": str(java_home)}
    directory.mkdir(parents=True, exist_ok=True)
    metadata = directory / GENERATOR_METADATA
    classes = directory / "build/gatling/classes"
    java, version = generator_java(environment)
    repository = Path.home() / ".m2/repository"
    project = ROOT / "harness/gatling"
    inputs = {
        f.relative_to(project).as_posix(): sha256_file(f)
        for f in [project / "pom.xml", *sorted((project / "src").rglob("*"))]
        if f.is_file()
    }

    def build_record():
        # Maven owns runtime precedence. Preserve its classpath order explicitly in evidence.
        classpath = (directory / "build/gatling-classpath").read_text().strip().split(os.pathsep)
        jars = [
            [str(Path(jar).relative_to(repository)), sha256_file(Path(jar))] for jar in classpath
        ]
        artifacts = {
            f.relative_to(classes).as_posix(): sha256_file(f)
            for f in sorted(classes.rglob("*"))
            if f.is_file()
        }
        return {"sources": inputs, "java": version, "classes": artifacts, "jars": jars}

    if metadata.is_file():
        restored = read_json(metadata)
        try:
            record = build_record()
        except FileNotFoundError:
            record = None
        if record and record["classes"] and restored.get("build") == record:
            jars = [repository / name for name, _ in record["jars"]]
            return list(gatling_prefix(java, (classes, *jars)))
        # Recompilation uses the same local Maven repository. Do not silently bless
        # changed JARs when the compiler can still read them.
        for name, digest in restored.get("build", {}).get("jars", []):
            path = repository / name
            if path.is_file() and sha256_file(path) != digest:
                raise ValueError(f"Checksum mismatch for cached Gatling dependency {name}")
    shutil.rmtree(directory / "build", ignore_errors=True)
    command = list(map(str, build_gatling(environment, directory, directory)))
    record = build_record()
    write_json(metadata, {"build": record})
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
        **{**profile, "scenario": scenario, "fixture_rate": cycle_fixture_rate(scenario, profile)}
    )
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
    master = fixed_seed("comparison", os.environ.get("BENCHMARK_COMPARISON_SEED"))
    seeds = {
        label: hashlib.sha256(f"{master}/{label}".encode()).hexdigest()[:32]
        for label in (*SCENARIOS, "order")
    }
    order_seed = seeds.pop("order")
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
        # Hash fixture bytes regardless of their location relative to the window evidence.
        # Timestamps and absolute replay paths describe this invocation rather than its inputs.
        fixtures = [
            f
            for directory in (
                workspace / "upload-input",
                workspace / "json-input",
                evidence / "generator-fixtures",
                path,
            )
            for f in directory.rglob("*")
            if f.is_file() and f.name not in {"preparation.json", WINDOW_INPUT}
        ]
        write_hash_manifest(path / "staged-inputs.sha256", workspace, fixtures)
        for f in fixtures:
            f.chmod(0o444)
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

    def export_generator_evidence(self, scenario, directory):
        tools = self.root.parent / "benchmark-tools"
        if scenario not in {"webhook", "websocket"}:
            shutil.copyfile(tools / "zrk/build.json", directory / "generator-build.json")
            return
        gatling = tools / "gatling"
        metadata = gatling / GENERATOR_METADATA
        record = read_json(metadata)["build"]
        shutil.copyfile(metadata, directory / GENERATOR_METADATA)
        (directory / "gatling-java-version.txt").write_text(record["java"], encoding="utf-8")
        (directory / "gatling-runtime-artifacts.txt").write_text(
            "".join(f"{digest}  {name}\n" for name, digest in record["jars"]), encoding="utf-8"
        )
        (directory / "gatling-build.sha256").write_text(
            "".join(f"{digest}  classes/{name}\n" for name, digest in record["classes"].items()),
            encoding="utf-8",
        )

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
        (path / WINDOW_INPUT).unlink()
        record_window_input(path, command, read_json(source / WINDOW_INPUT)["seed"], endpoint)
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
