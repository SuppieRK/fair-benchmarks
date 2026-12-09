"""Replay the real seven workload input builders independently of generator installation."""

import os
from pathlib import Path

import pytest

from harness import cycle_inputs, peak
from harness.runtime import read_json, sha256_file, write_json


def test_cycle_replays_identical_corpora_at_two_distinct_launch_origins(tmp_path, monkeypatch):
    tools = {"zrk": "/tools/zrk", "gatling": ["/tools/java", "-cp", "/tools/gatling"]}
    monkeypatch.setattr(cycle_inputs, "cycle_tools", lambda _: tools)
    monkeypatch.setattr(peak, "checked_zrk", lambda binary: (binary, {"zrk": "pinned"}))
    monkeypatch.setenv("BENCHMARK_COMPARISON_SEED", "31" * 16)
    cpu = min(os.sched_getaffinity(0))
    profiles = {
        scenario: {
            "fixture_rate": 8,
            "load_cpus": [cpu],
            "concurrency": 2,
            "warmup_seconds": 10,
            "later_warmup_seconds": 5,
        }
        for scenario in cycle_inputs.SCENARIOS
    }
    cycle_inputs.stage_inputs(tmp_path, profiles, {})
    root = tmp_path / "benchmark-stage"
    inputs = cycle_inputs.StagedInputs(root, read_json(root / "stage.json"))
    for scenario in profiles:
        spec = ("measurement-1", 10)
        workspace = root / cycle_inputs.stage_key(scenario, *spec)
        source = workspace / "evidence" / spec[0]
        manifest = source / "staged-inputs.sha256"
        checksums = {}
        for line in manifest.read_text().splitlines():
            digest, name = line.split("  ", 1)
            assert name not in checksums
            assert digest == sha256_file(workspace / name)
            assert (workspace / name).stat().st_mode & 0o222 == 0
            checksums[name] = digest
        assert list(checksums) == sorted(checksums)
        if scenario != "health":
            assert checksums
        assert all(Path(name).name not in {"preparation.json", "input.json"} for name in checksums)
        if scenario == "upload":
            assert any(name.endswith(".multipart") for name in checksums)
        elif scenario == "json":
            assert "json-input/measurement-1/corpus.tsv" in checksums
        elif scenario in {"catalog", "download"}:
            assert any("generator-fixtures/" in name for name in checksums)

        for launch in (1, 2):
            destination = tmp_path / f"launch-{launch}" / scenario
            destination.mkdir(parents=True)
            endpoint = f"http://target-{launch}.invalid:8080"
            driver, replay = inputs.prepare(endpoint, destination, scenario, spec)
            assert driver.config.fixture_rate == 8
            assert str(replay.path) in " ".join(replay.command)
            assert str(source) not in " ".join(replay.command)
            target = endpoint.replace("http://", "ws://") if scenario == "websocket" else endpoint
            assert target in " ".join(replay.command)
            if scenario == "json":
                assert Path(replay.command[-3]).is_file()
            if scenario == "upload":
                assert Path(replay.command[-3]).is_file()
            if scenario in {"catalog", "download"}:
                assert Path(replay.command[-3]).is_file()
            if scenario == "webhook":
                assert (replay.path / "measurement/corpus.tsv").is_file()
            if scenario == "websocket":
                assert (replay.path / "corpus.tsv").is_file()
            assert (
                read_json(replay.path / "input.json")["seed"]
                == read_json(source / "input.json")["seed"]
            )
            assert target not in (replay.path / "input.json").read_text()
            inputs.release(scenario, replay)
            assert not list(replay.path.rglob("*.tsv"))
            assert (replay.path / manifest.name).read_bytes() == manifest.read_bytes()
        assert all(sha256_file(workspace / name) == digest for name, digest in checksums.items())


def test_preflight_reserves_only_variants_on_the_recorded_schedule(tmp_path, monkeypatch):
    from types import SimpleNamespace

    profiles = {
        name: {"warmup_seconds": 10, "later_warmup_seconds": 5} for name in cycle_inputs.SCENARIOS
    }
    # A recorded order with health always first never stages a ten-second catalog warm-up.
    monkeypatch.setattr(
        cycle_inputs, "cycle_order", lambda *_: ["health", *sorted(set(profiles) - {"health"})]
    )
    visits = []

    def record(name, _profile, seconds):
        visits.append((name, seconds))
        return 1

    monkeypatch.setattr(cycle_inputs, "staged_bytes", record)
    monkeypatch.setattr("shutil.disk_usage", lambda _: SimpleNamespace(free=100))
    cycle_inputs.check_fixture_disk(tmp_path, profiles)
    assert visits.count(("catalog", 10)) == 1
    assert visits.count(("health", 10)) == 2


def test_websocket_preflight_reserves_the_template_pool():
    from harness.message_templates import TEMPLATE_COUNT, WEBSOCKET_RECIPE

    profile = {"fixture_recipe": WEBSOCKET_RECIPE}
    assert cycle_inputs.staged_bytes("websocket", profile, 10) == TEMPLATE_COUNT * (4096 + 1024)


def test_v7_corpus_capacity_allows_explicit_profile_overrides():
    assert cycle_inputs.cycle_fixture_rate("upload", {}) == 640
    assert cycle_inputs.cycle_fixture_rate("json", {}) > 640
    assert cycle_inputs.cycle_fixture_rate("upload", {"fixture_rate": 732}) == 732


def test_cache_replays_maven_order_and_exports_validated_provenance(tmp_path, monkeypatch):
    tools = tmp_path / "benchmark-tools"
    gatling = tools / "gatling"
    repository = tmp_path / ".m2/repository"
    repository.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(
        cycle_inputs, "generator_java", lambda env: (Path("/tools/java"), "pinned JDK\n")
    )
    jars = [repository / name for name in ("z.jar", "a.jar")]
    for jar in jars:
        jar.write_bytes(jar.name.encode())
    builds = []

    def build(env, directory, evidence):
        builds.append(directory)
        classes = directory / "build/gatling/classes"
        classes.mkdir(parents=True)
        entries = classes / "bench/runner"
        entries.mkdir(parents=True)
        for name in ("WebhookSimulation", "RoomPeak"):
            (entries / f"{name}.class").write_bytes(b"compiled")
        classpath = os.pathsep.join(map(str, jars))
        (directory / "build/gatling-classpath").write_text(classpath)
        return cycle_inputs.gatling_prefix("/tools/java", (classes, *jars))

    monkeypatch.setattr(cycle_inputs, "build_gatling", build)
    monkeypatch.setattr(cycle_inputs, "install_java", lambda _: Path("/tools"))
    proof = cycle_inputs.prepare_driver(tmp_path)
    assert proof.read_bytes() == (gatling / "generator.json").read_bytes()
    with pytest.raises(ValueError, match="fresh build directory"):
        cycle_inputs.prepare_driver(tmp_path)
    monkeypatch.setenv("BENCHMARK_DRIVER_PROOF", str(proof))
    binary = tools / "zrk/zrk"
    binary.parent.mkdir()
    binary.touch()
    monkeypatch.setattr(cycle_inputs, "checked_zrk", lambda _: None)
    cold = cycle_inputs.cycle_tools(tmp_path)["gatling"]
    approved = read_json(proof)
    write_json(proof, {"build": {}})
    with pytest.raises(ValueError, match="pre-measurement build"):
        cycle_inputs.cycle_tools(tmp_path)
    write_json(proof, approved)
    metadata = gatling / "generator.json"
    write_json(metadata, {**read_json(metadata), "flags": ["-Xmx8m"]})
    warm = cycle_inputs.gatling_command_prefix(gatling, "/tools")
    assert cold == warm
    assert cold[-1].split(os.pathsep)[1:] == list(map(str, jars))
    assert len(builds) == 1
    inputs = cycle_inputs.StagedInputs(tmp_path / "benchmark-stage", {})
    provenance = tmp_path / "webhook"
    provenance.mkdir()
    inputs.export_generator_evidence("webhook", provenance)
    assert (provenance / "gatling-java-version.txt").read_text() == "pinned JDK\n"
    assert (provenance / "gatling-runtime-artifacts.txt").read_text().splitlines() == [
        f"{sha256_file(jar)}  {jar.name}" for jar in jars
    ]
    assert (
        "classes/bench/runner/RoomPeak.class" in (provenance / "gatling-build.sha256").read_text()
    )
    assert "pom.xml" in read_json(provenance / "generator.json")["build"]["sources"]
    classes = gatling / "build/gatling/classes"
    (classes / "bench/runner/RoomPeak.class").write_bytes(b"changed")
    assert cycle_inputs.gatling_command_prefix(gatling, "/tools") == cold
    assert len(builds) == 2
    record = read_json(metadata)
    missing = "bench/runner/WebhookSimulation.class"
    del record["build"]["classes"][missing]
    (classes / missing).unlink()
    write_json(metadata, record)
    assert cycle_inputs.gatling_command_prefix(gatling, "/tools") == cold
    assert len(builds) == 3
    jars[0].write_bytes(b"changed")
    with pytest.raises(ValueError, match="cached Gatling dependency"):
        cycle_inputs.gatling_command_prefix(gatling, "/tools")
