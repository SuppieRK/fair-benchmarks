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


def test_remote_builds_are_scoped_to_one_run_and_removed_on_cancel(tmp_path, monkeypatch):
    import sys

    from harness import remote_target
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
    worker = """
import sys
from pathlib import Path
from harness import runtime, target_worker
def prepare(adapter, workspace):
    build = workspace / 'build'
    build.mkdir(parents=True)
    (build / 'app.py').write_text('pass')
    evidence = workspace / 'evidence'
    evidence.mkdir()
    (evidence / 'application-build.sha256').write_text('app')
    (evidence / 'runtime-artifacts.txt').write_text('dep')
    return runtime.PreparedAdapter(adapter, 'fixture', [sys.executable, build / 'app.py'], {})

runtime.Adapter.prepare = prepare
target_worker.TARGET_LOCK = Path(sys.argv[1])
target_worker.check_revision = lambda request: None
target_worker.main(sys.stdin.buffer, sys.stdout.buffer)
"""
    monkeypatch.setattr(
        TargetProfile,
        "command",
        lambda self, ssh: [sys.executable, "-B", "-c", worker, str(tmp_path / "lock")],
    )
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
