"""Whole-server target preparation and launch contracts."""

import json
import os
import sys
import tarfile
from pathlib import Path
from time import monotonic

import pytest

from harness import remote_target, runtime
from harness.bundle_transfer import ROLES, archive_path, bundle_metadata
from harness.peak_messages import signing_key
from harness.remote_target import TargetProfile
from harness.target_contract import check_target_ready, target_ready
from harness.verify import SCENARIOS


def test_java_storage_probe_uses_workload_identity_and_environment(tmp_path, monkeypatch):
    import subprocess
    from types import SimpleNamespace

    from harness import target_isolation
    from harness.conformance.test_upload import java_storage_check

    target = SimpleNamespace(
        adapter=SimpleNamespace(command=["java", "-cp", "app.jar", "Main"]),
        context=tmp_path,
        uploads=tmp_path / "uploads",
    )
    monkeypatch.setenv("SUPERVISOR_ONLY", "private")
    monkeypatch.setattr(target_isolation, "isolated_workspace", lambda: tmp_path)
    monkeypatch.setattr(os, "chown", lambda *args, **kwargs: None)

    def launch(argv, *, env, **kwargs):
        assert "--reuid=1" in argv
        assert "--regid=1" in argv
        assert argv.index("--clear-groups") < argv.index("java")
        assert argv.index("--no-new-privs") < argv.index("java")
        assert "SUPERVISOR_ONLY" not in env
        spool = Path(env["BENCH_SPOOL_DIR"])
        assert spool.parent == target.context
        assert spool.is_dir()
        return subprocess.CompletedProcess(argv, 42)

    monkeypatch.setattr(subprocess, "run", launch)
    assert java_storage_check(target, "doc-001", "halt") == 42
    assert list(target.context.iterdir()) == []


@pytest.mark.parametrize("linked_jar", (False, True))
def test_reused_build_verifies_the_files_the_process_will_execute(tmp_path, linked_jar):
    adapter = runtime.Adapter("java", "javalin")
    build = tmp_path / "build"
    classes = build / "classes"
    classes.mkdir(parents=True)
    (classes / "Main.class").write_bytes(b"compiled")
    cached = tmp_path / "cached.jar"
    cached.write_bytes(b"resolved dependency")
    jar = cached
    if linked_jar:
        jar = tmp_path / "dependency.jar"
        jar.symlink_to(cached)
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
    cached.write_bytes(b"changed cached dependency")
    with pytest.raises(ValueError, match="prepared build"):
        runtime.reuse_prepared_build(adapter, tmp_path, descriptor)


def loopback_profile(tmp_path, monkeypatch):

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
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from harness import runtime, target_worker
def install_bundle(path, adapter, workspace):
    assert path.read_text() == path.name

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
    if os.environ.get('TEST_MUTATE_BUILD'):
        with (build / 'app.py').open('a') as app:
            app.write('Path(__file__).unlink()\n')
    evidence = workspace / 'evidence'
    evidence.mkdir()
    (evidence / 'application-build.sha256').write_text('app')
    (evidence / 'runtime-artifacts.txt').write_text('dep')
    return runtime.PreparedAdapter(adapter, 'fixture', [sys.executable, build / 'app.py'], {})

def install_conformance(path, workspace):
    import sysconfig
    assert path.read_text() == path.name
    venv = workspace / 'venv'
    packages = Path(sysconfig.get_path('purelib', scheme='venv', vars={'base':str(venv),'platbase':str(venv)}))
    for module in ('pytest','pytest_bdd'):
        (packages / module).mkdir(parents=True)
        (packages / module / '__init__.py').touch()
    return workspace / 'venv/bin/python'

sys.modules['harness.jdk'] = SimpleNamespace(install_archive=lambda path, home, release: home)
sys.modules['harness.run_bundle'] = SimpleNamespace(install_bundle=install_bundle, install_conformance=install_conformance)
target_worker.TARGET_LOCK = Path(sys.argv[1])
target_worker.check_revision = lambda request: None
target_worker.check_updates = lambda: None
with os.fdopen(os.dup(sys.stdout.fileno()), "wb") as output:
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    target_worker.main(sys.stdin.buffer, output)
'''
    monkeypatch.setattr(
        TargetProfile,
        "command",
        lambda self, ssh=None: [sys.executable, "-B", "-c", worker, str(tmp_path / "lock")],
    )
    return profile


def bundle_inputs(path):
    for role in ROLES:
        archive = archive_path(path, role)
        archive.write_text(archive.name)
    runtime.write_json(archive_path(path, "release"), {"build": "27.0.1+1"})
    return bundle_metadata(path)


def test_launch_binds_jdk_verification_to_the_sealed_install_evidence(tmp_path, monkeypatch):
    import platform
    from types import SimpleNamespace

    from harness import target_session

    base = tmp_path / "prepared-fixture"
    directory = base / "java/javalin"
    (directory / "evidence").mkdir(parents=True)
    identity = {"bytes": 50, "sha256": "a" * 64}
    runtime.write_json(directory / "bundle-transfer.json", identity)
    runtime.write_json(
        directory / "evidence/runtime-jdk.json",
        {
            "build": "27.0.2+1",
            "architecture": platform.machine(),
            "archive_sha256": "b" * 64,
            "release_sha256": "d" * 64,
        },
    )
    release = {"build": "27.0.2+1", "packages": {platform.machine(): {"sha256": "c" * 64}}}
    runtime.write_json(archive_path(base, "release"), release)
    request = {
        "workspace_dir": str(tmp_path),
        "language": "java",
        "adapter": "javalin",
        "prepared_build": {
            "build_id": base.name,
            "bundle_sha256": identity["sha256"],
            "bundle_bytes": identity["bytes"],
        },
    }
    monkeypatch.setattr(target_session, "reuse_prepared_build", lambda *args: object())
    monkeypatch.setitem(
        sys.modules, "harness.jdk", SimpleNamespace(verify_installed_java=lambda *args: None)
    )
    with (
        pytest.raises(ValueError, match="JDK release differs from sealed"),
        target_session.external_session(request, tmp_path / "launch"),
    ):
        pytest.fail("A changed release record reached the launch")


def test_worker_rejects_mismatched_bundle_before_installation(tmp_path, monkeypatch):
    from io import BytesIO

    from harness import target_worker

    monkeypatch.setattr(target_worker, "TARGET_LOCK", tmp_path / "lock")
    monkeypatch.setattr(target_worker, "check_revision", lambda request: None)
    request = {
        "workspace_dir": str(tmp_path / "work"),
        "server": "java/javalin",
        "bundles": dict.fromkeys(ROLES, {"sha256": "0" * 64, "bytes": 5}),
    }
    with pytest.raises(ValueError, match="candidate bundle checksum"):
        target_worker.serve_prepared_builds(request, BytesIO(b"wrong"), BytesIO())
    assert not list((tmp_path / "work").iterdir())


def test_remote_builds_are_scoped_to_one_run_and_removed_on_cancel(tmp_path, monkeypatch):

    profile = loopback_profile(tmp_path, monkeypatch)
    base = Path(profile.workspace_dir)
    candidate = runtime.Adapter("python", "aiohttp")
    expected = bundle_inputs(tmp_path)

    def cancel_during_build_lease():
        with remote_target.prepared_target_builds(profile, candidate, tmp_path, expected) as builds:
            assert set(builds) == {"python/aiohttp-control", "python/aiohttp"}
            assert all(
                len(value["build_sha256"]) == len(value["dependencies_sha256"]) == 64
                for value in builds.values()
            )
            assert builds["python/aiohttp"]["bundle_sha256"] == expected["candidate"]["sha256"]
            assert len(list(base.rglob("app.py"))) == 2
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        cancel_during_build_lease()
    assert list(base.iterdir()) == []


def test_worker_rejects_missing_offline_conformance_before_startup(tmp_path, monkeypatch):
    profile = loopback_profile(tmp_path, monkeypatch)
    adapter = runtime.Adapter("python", "aiohttp")
    (tmp_path / "evidence").mkdir()
    with remote_target.prepared_target_builds(
        profile, adapter, tmp_path, bundle_inputs(tmp_path)
    ) as builds:
        descriptor = builds["python/aiohttp"]
        lease = Path(profile.workspace_dir) / descriptor["build_id"]
        next((lease / "conformance").rglob("pytest_bdd/__init__.py")).unlink()
        session = remote_target.RemoteTargetSession(
            adapter, tmp_path, profile, load_cpus=(min(os.sched_getaffinity(0)),)
        )
        seeds = dict.fromkeys(SCENARIOS, "e" * 32)
        cycle = session.running_cycle(SCENARIOS, seeds, descriptor, 2)
        with pytest.raises(ValueError, match="installed conformance"), cycle:
            pytest.fail("A missing verifier reached launch")


def test_cycle_readiness_binds_every_seed_launch_and_prepared_build():

    build = {
        "build_id": "prepared-fixture",
        "bundle_bytes": 100,
        "bundle_sha256": "7" * 64,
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


@pytest.mark.parametrize(
    ("mutate_build", "failure"),
    [("", "never became ready"), ("1", "prepared build files have changed")],
)
def test_cycle_launch_prepares_seeded_fixtures_before_process_starts(
    tmp_path, monkeypatch, mutate_build, failure
):
    monkeypatch.setenv("TEST_MUTATE_BUILD", mutate_build)

    profile = loopback_profile(tmp_path, monkeypatch)
    adapter = runtime.Adapter("python", "aiohttp")
    seeds = {key: f"{index:032x}" for index, key in enumerate(SCENARIOS)}
    (tmp_path / "evidence").mkdir()
    with remote_target.prepared_target_builds(
        profile, adapter, tmp_path, bundle_inputs(tmp_path)
    ) as builds:
        session = remote_target.RemoteTargetSession(
            adapter, tmp_path, profile, load_cpus=(min(os.sched_getaffinity(0)),)
        )
        cycle = session.running_cycle(SCENARIOS, seeds, builds["python/aiohttp"], 2)
        with pytest.raises(ValueError, match=failure), cycle:
            pytest.fail("worker unexpectedly reported readiness")
    with tarfile.open(tmp_path / "evidence/remote-target.tar.gz") as archive:
        log = json.load(archive.extractfile("evidence/target/adapter.log"))
        assert log["catalog"] > 16000
        assert log["key"] == signing_key(seeds["webhook"]).hex()
        assert log["files"] >= 128
        assert archive.extractfile("evidence/application-build.sha256").read() == b"app"
        cycle = json.load(archive.extractfile("evidence/target/cycle.json"))
        assert cycle["seeds"] == seeds
        assert [(phase["name"], phase["status"]) for phase in cycle["phases"]] == [
            ("fixtures", "passed"),
            ("startup", "failed"),
        ]
        for phase in cycle["phases"]:
            assert min(phase["started_utc_ns"], phase["finished_utc_ns"]) > 0
            assert phase["finished_monotonic_ns"] >= phase["started_monotonic_ns"] > 0

    public = runtime.read_json(tmp_path / "evidence/remote-target.json")
    assert public["order"] == list(SCENARIOS)
    assert public["launch"] == 2
    assert "build_id" not in str(public)


def test_cancel_with_an_unresponsive_target_reaps_control_process(tmp_path, monkeypatch):

    profile = loopback_profile(tmp_path, monkeypatch)
    worker = """
import json, os, sys, time
from pathlib import Path
from harness.target_contract import target_ready
request = json.loads(sys.stdin.readline())
Path(sys.argv[1]).write_text(str(os.getpid()))
print(json.dumps(target_ready(request)), flush=True)
sys.stdin.readline()
time.sleep(5)
"""
    pid_file = tmp_path / "pid"
    monkeypatch.setattr(
        type(profile), "command", lambda self: [sys.executable, "-B", "-c", worker, str(pid_file)]
    )
    monkeypatch.setattr(remote_target, "CLEANUP_SECONDS", 0.1)
    monkeypatch.setattr("harness.ssh_transport.CLEANUP_SECONDS", 0.1)
    (tmp_path / "evidence").mkdir()
    session = remote_target.RemoteTargetSession(
        runtime.Adapter("python", "aiohttp"),
        tmp_path,
        profile,
        load_cpus=(min(os.sched_getaffinity(0)),),
    )
    build = dict(
        build_id="prepared-fixture",
        bundle_bytes=100,
        bundle_sha256="7" * 64,
        build_sha256="0" * 64,
        dependencies_sha256="1" * 64,
        launch_sha256="2" * 64,
    )
    cycle = session.running_cycle(SCENARIOS, dict.fromkeys(SCENARIOS, "3" * 32), build, 2)
    with pytest.raises(KeyboardInterrupt), cycle:
        cancelled = monotonic()
        raise KeyboardInterrupt
    assert monotonic() - cancelled < 2
    assert not Path("/proc", pid_file.read_text()).exists()


def test_upload_window_reset_refuses_to_delete_an_active_writer(tmp_path):
    from types import SimpleNamespace

    from harness.target_session import LocalTargetSession

    adapter = runtime.Adapter("python", "aiohttp")
    prepared = runtime.PreparedAdapter(adapter, "test", [sys.executable], {})
    session = LocalTargetSession(adapter, tmp_path, (), load_cpus=(), prepared=prepared)
    session.target.uploads.mkdir()
    session.target.process = SimpleNamespace(pid=os.getpid())
    file = session.target.uploads / "accepted.bin"
    with file.open("wb"):
        with pytest.raises(ValueError, match="still open"):
            session.reset_uploads()
        assert file.exists()
    assert session.reset_uploads() == {"files_removed": 1}
    assert list(session.target.uploads.iterdir()) == []
