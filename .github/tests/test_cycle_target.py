"""Whole-server target preparation and launch contracts."""

from pathlib import Path

import pytest

from harness import runtime


def test_reused_build_verifies_the_files_the_process_will_execute(tmp_path):
    adapter = runtime.Adapter("java", "javalin")
    build = tmp_path / "build"
    classes = build / "classes"
    classes.mkdir(parents=True)
    (classes / "Main.class").write_bytes(b"compiled")
    jar = tmp_path / "dependency.jar"
    jar.write_bytes(b"resolved dependency")
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    (evidence / "application-build.sha256").write_text("application manifest")
    (evidence / "runtime-artifacts.txt").write_text("dependency manifest")
    runtime.write_json(evidence / "runtime-profile.json", {"framework_version": "1"})
    prepared = runtime.PreparedAdapter(
        adapter, "1", [Path("/bin/true"), "-cp", f"{classes}:{jar}", "Main"], {}
    )
    descriptor = runtime.seal_prepared_build(prepared, tmp_path)
    assert runtime.reuse_prepared_build(adapter, tmp_path, descriptor).version == "1"
    jar.write_bytes(b"changed cached dependency")
    with pytest.raises(ValueError, match="prepared build"):
        runtime.reuse_prepared_build(adapter, tmp_path, descriptor)


def loopback_profile(tmp_path, monkeypatch):
    import sys

    from harness.remote_target import TargetProfile

    base = tmp_path / "prepared"
    profile = TargetProfile(
        "fixture",
        str(runtime.ROOT),
        sys.executable,
        str(base),
        "a" * 40,
        8080,
        "http://127.0.0.1:8080",
        "local",
        60,
    )
    worker = r'''
import sys
from pathlib import Path
from harness import runtime, target_worker
def prepare(adapter, workspace):
    build = workspace / 'build'
    build.mkdir(parents=True)
    (build / 'app.py').write_text("""
import json, os
from pathlib import Path
fixtures = Path(os.environ["BENCH_FIXTURE_DIR"])
print(json.dumps({
    "catalog": len(json.loads((fixtures / "catalog.json").read_bytes())),
    "key": (fixtures / "signing-key").read_bytes().hex(),
    "files": len(list((fixtures / "files").glob("dl-*.bin"))),
}))
""")
    evidence = workspace / 'evidence'
    evidence.mkdir()
    (evidence / 'application-build.sha256').write_text('app')
    (evidence / 'runtime-artifacts.txt').write_text('dep')
    return runtime.PreparedAdapter(adapter, 'fixture', [sys.executable, build / 'app.py'], {})

runtime.Adapter.prepare = prepare
target_worker.TARGET_LOCK = Path(sys.argv[1])
target_worker.check_revision = lambda request: None
with __import__("os").fdopen(__import__("os").dup(sys.stdout.fileno()), "wb") as output:
    __import__("os").dup2(sys.stderr.fileno(), sys.stdout.fileno())
    target_worker.main(sys.stdin.buffer, output)
'''
    monkeypatch.setattr(
        TargetProfile,
        "command",
        lambda self, ssh=None: [sys.executable, "-B", "-c", worker, str(tmp_path / "lock")],
    )
    return profile


def test_remote_builds_are_scoped_to_one_run_and_removed_on_cancel(tmp_path, monkeypatch):
    from harness import remote_target

    profile = loopback_profile(tmp_path, monkeypatch)
    base = Path(profile.workspace_dir)
    adapters = [runtime.Adapter("python", "aiohttp-control"), runtime.Adapter("python", "aiohttp")]
    with pytest.raises(KeyboardInterrupt):
        with remote_target.prepared_target_builds(profile, adapters, None) as builds:
            assert set(builds) == {"python/aiohttp-control", "python/aiohttp"}
            assert all(
                len(value["build_sha256"]) == len(value["dependencies_sha256"]) == 64
                for value in builds.values()
            )
            assert len(list(base.rglob("app.py"))) == 2
            raise KeyboardInterrupt
    assert list(base.iterdir()) == []


def test_cycle_readiness_binds_every_seed_launch_and_prepared_build():
    from harness.target_contract import check_target_ready, target_ready
    from harness.verify import SCENARIOS

    build = {
        "build_id": "prepared-fixture",
        "build_sha256": "a" * 64,
        "dependencies_sha256": "b" * 64,
        "launch_sha256": "c" * 64,
    }
    identity = {
        "adapter": "aiohttp",
        "language": "python",
        "scenario": "cycle",
        "revision": "d" * 40,
        "run_id": "e" * 32,
        "order": list(SCENARIOS),
        "seeds": {key: f"{index:032x}" for index, key in enumerate(SCENARIOS)},
        "launch": 2,
        "prepared_build": build,
    }
    reply = target_ready(identity)
    check_target_ready(reply, identity)
    for field, altered in (
        ("order", list(reversed(SCENARIOS))),
        ("seeds", {**identity["seeds"], "catalog": "f" * 32}),
        ("launch", 3),
        ("prepared_build", {**build, "build_sha256": "1" * 64}),
    ):
        with pytest.raises(ValueError, match="another benchmark launch"):
            check_target_ready({**reply, field: altered}, identity)


def test_cycle_launch_prepares_seeded_fixtures_before_process_starts(tmp_path, monkeypatch):
    import json
    import os
    import tarfile

    from harness import remote_target
    from harness.peak_messages import signing_key
    from harness.verify import SCENARIOS

    profile = loopback_profile(tmp_path, monkeypatch)
    adapter = runtime.Adapter("python", "aiohttp")
    seeds = {key: f"{index:032x}" for index, key in enumerate(SCENARIOS)}
    (tmp_path / "evidence").mkdir()
    with remote_target.prepared_target_builds(profile, [adapter]) as builds:
        session = remote_target.RemoteTargetSession(
            adapter, tmp_path, profile, load_cpus=(min(os.sched_getaffinity(0)),)
        )
        with pytest.raises(ValueError, match="never became ready"):
            with session.running_cycle(SCENARIOS, seeds, builds["python/aiohttp"], 2):
                pytest.fail("worker unexpectedly reported readiness")
    with tarfile.open(tmp_path / "evidence/remote-target.tar.gz") as archive:
        log = json.load(archive.extractfile("evidence/target/adapter.log"))
        assert log["catalog"] > 16000
        assert log["key"] == signing_key(seeds["webhook"]).hex()
        assert log["files"] >= 128
        assert archive.extractfile("evidence/application-build.sha256").read() == b"app"
    public = runtime.read_json(tmp_path / "evidence/remote-target.json")
    assert public["order"] == list(SCENARIOS)
    assert public["launch"] == 2
    assert "build_id" not in str(public)
