"""Exercise the freeze boundaries and the failure cases that guard publication."""

import gzip
import hashlib
import io
import subprocess
import tarfile
import zipfile
from pathlib import Path

import pytest

from harness import benchmark_identity
from harness.evidence_audit import audit_evidence
from harness.reference_path import reference_server, sample_reference
from harness.target_contract import check_contract


def test_publication_reads_the_measured_commits_input_policy(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path)

    git("init", "--quiet")
    module = tmp_path / "harness"
    module.mkdir()
    (module / "peak.py").write_text("measured")
    (module / "retired_host.py").write_text("hosting")
    (module / "benchmark_identity.py").write_text(
        "HOSTING_MODULES = {'harness/retired_host.py'}\nPUBLICATION_MODULES = {'harness/publication.py'}\n"
        "SHARED_INPUTS = ('old.lock',)\nraise AssertionError('must never execute')\n"
    )
    (tmp_path / "old.lock").write_text("pinned")
    git("add", ".")
    git("-c", "user.name=Test", "-c", "user.email=t@example.org", "commit", "-qm", "measured")
    entries = git("ls-tree", "-r", "-z", "HEAD", "--", "harness", "old.lock")
    expected = hashlib.sha256(
        b"".join(
            entry + b"\0"
            for entry in entries.split(b"\0")
            if entry and not entry.endswith(b"retired_host.py")
        )
    ).hexdigest()
    (module / "benchmark_identity.py").write_text("raise RuntimeError('publisher checkout')")
    assert benchmark_identity.measurement_revision("HEAD", root=tmp_path) == expected


def test_manifest_excludes_submission_and_provider_but_hashes_control_changes(tmp_path):

    def commit():
        subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=t@example.org",
                "commit",
                "-qm",
                "change",
            ],
            cwd=tmp_path,
            check=True,
        )
        return benchmark_identity.measurement_revision("HEAD", root=tmp_path)

    subprocess.run(["git", "init", "--quiet"], cwd=tmp_path, check=True)
    (tmp_path / "harness").mkdir()
    manifest = tmp_path / "harness/measurement-inputs.json"
    manifest.write_bytes((benchmark_identity.ROOT / benchmark_identity.MANIFEST).read_bytes())
    control = tmp_path / "controls/aiohttp/app.py"
    control.parent.mkdir(parents=True)
    control.write_text("fixed control")
    original = commit()
    (tmp_path / "harness/scaleway_target.py").write_text("different machine")
    (tmp_path / "harness/benchmark_hosting.py").write_text("different upload and timeout")
    uploader = tmp_path / ".github/benchmark-artifacts/upload.mjs"
    uploader.parent.mkdir(parents=True)
    uploader.write_text("changed upload client")
    candidate = tmp_path / "python/aiohttp/app.py"
    candidate.parent.mkdir(parents=True)
    candidate.write_text("upgraded submission")
    assert commit() == original
    (tmp_path / "harness/benchmark_actions.py").write_text("different launch order")
    changed_order = commit()
    assert changed_order != original
    for name in ("target_worker", "remote_target"):
        before = benchmark_identity.measurement_revision("HEAD", root=tmp_path)
        (tmp_path / f"harness/{name}.py").write_text("changed measurement")
        assert commit() != before
    control.write_text("changed measurement")
    assert commit() != changed_order


def test_rejects_an_incompatible_target_before_workload():
    check_contract({"contract_version": 6})
    for version in (None, True, 1, 2, 3, 4, 5):
        with pytest.raises(ValueError, match="Incompatible benchmark target session contract"):
            check_contract({"contract_version": version})


def test_reference_endpoint_samples_the_public_http_contract():
    with reference_server(0) as port:
        samples = sample_reference(f"http://127.0.0.1:{port}", transfer_seconds=0.1)
    transfers = samples.pop("transfer")
    assert set(transfers) == {"upload", "download"}
    for reading in transfers.values():
        assert reading["verified_bytes"] > 0
        assert reading["elapsed_ns"] >= 100_000_000
    assert set(samples.pop("payload_stages")) == {"small", "bulk"}
    assert set(samples) == {"small", "bulk"}
    assert all(len(values) == 5 and min(values) > 0 for values in samples.values())


def test_audit_reads_gzip_inside_jar_inside_evidence(tmp_path):
    path = tmp_path / "nested.tar.gz"
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as jar:
        jar.writestr("payload.bin", gzip.compress(b"private marker"))
    with tarfile.open(path, "w:gz") as archive:
        member = tarfile.TarInfo("tool-output.bin")
        member.size = packed.tell()
        archive.addfile(member, io.BytesIO(packed.getvalue()))
    audit_evidence(path, (b"unrelated",))
    with pytest.raises(ValueError, match="private connection"):
        audit_evidence(path, (b"private marker",))


def test_audit_scans_binary_evidence_that_only_matches_gzip_magic(tmp_path):
    payload = b"\x1f\x8b\x00\x00" + b"\x00" * 6 + b"private marker"
    nested = io.BytesIO()
    with tarfile.open(fileobj=nested, mode="w:gz") as archive:
        member = tarfile.TarInfo("payload.bin")
        member.size = len(payload)
        archive.addfile(member, io.BytesIO(payload))
    path = tmp_path / "evidence.tar.gz"
    with tarfile.open(path, "w:gz") as archive:
        member = tarfile.TarInfo("remote-target.tar.gz")
        member.size = nested.tell()
        archive.addfile(member, io.BytesIO(nested.getvalue()))

    audit_evidence(path, (b"unrelated",))
    with pytest.raises(ValueError, match="private connection"):
        audit_evidence(path, (b"private marker",))


def test_audit_recurses_into_partial_nested_archives(tmp_path):
    payload = b"private synthetic marker"
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        member = tarfile.TarInfo("test.json")
        member.size = len(payload)
        archive.addfile(member, io.BytesIO(payload))
    outer = tmp_path / "outer.tar.gz"
    nested = buffer.getvalue()
    with tarfile.open(outer, "w:gz") as archive:
        member = tarfile.TarInfo("remote-target.tar.gz.partial")
        member.size = len(nested)
        archive.addfile(member, io.BytesIO(nested))
    with pytest.raises(ValueError, match="private connection information"):
        audit_evidence(outer, (payload,))


def test_bundle_upload_requires_clean_contents_and_exact_build_output(tmp_path):
    from harness.benchmark_hosting import stage_public_bundles
    from harness.bundle_transfer import ROLES, archive_path, bundle_metadata

    inputs = tmp_path / "benchmark-input-bundles"
    inputs.mkdir()
    for role in ROLES:
        with tarfile.open(archive_path(inputs, role), "w:gz") as archive:
            packed = io.BytesIO()
            with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as jar:
                jar.writestr("payload.bin", gzip.compress(b"unique-marker"))
            payload = packed.getvalue()
            member = tarfile.TarInfo("lib.jar")
            member.size = len(payload)
            archive.addfile(member, io.BytesIO(payload))
    expected = bundle_metadata(inputs)
    with pytest.raises(ValueError, match="private connection"):
        stage_public_bundles(tmp_path, expected, (b"unique-marker",))
    public = tmp_path / "benchmark-audited-bundles"
    assert not public.exists()
    with pytest.raises(ValueError, match="build job"):
        stage_public_bundles(
            tmp_path, {**expected, "candidate": expected["candidate"] | {"bytes": 1}}, (b"other",)
        )
    assert not public.exists()
    stage_public_bundles(tmp_path, expected, (b"other",))
    assert sorted(p.name for p in public.iterdir()) == ["candidate.tar.gz", "control.tar.gz"]


def test_external_cli_assembles_only_complete_target_inputs(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace

    from harness import bundle_transfer
    from harness.runtime import read_json

    release = {"build": "27.0.2+1"}

    def fetch(expected, path):
        assert expected == release
        path.write_bytes(b"target-jdk")

    home_seen = []

    def install(archive, home, expected):
        assert expected == release
        assert archive.read_bytes() == b"target-jdk"
        home_seen.append(str(home))
        return home

    def build(args, *, check, env):
        assert args[1:6] == ["-B", "-m", "harness.run_bundle", "--server", "java/javalin"]
        assert check
        assert env["JAVA_HOME"] == env["PILOT_JAVA_HOME"] == home_seen[0]
        for role in ("control", "candidate", "conformance"):
            (Path(args[-1]) / f"{role}.tar.gz").write_bytes(role.encode())

    monkeypatch.setitem(
        sys.modules,
        "harness.jdk",
        SimpleNamespace(
            current_release=lambda: release, fetch_archive=fetch, install_archive=install
        ),
    )
    monkeypatch.setattr(subprocess, "run", build)
    out = tmp_path / "inputs"
    bundle_transfer.build_inputs("java/javalin", out)
    assert sorted(p.name for p in out.iterdir()) == [
        "candidate.tar.gz",
        "conformance.tar.gz",
        "control.tar.gz",
        "target-temurin.tar.gz",
        "temurin-release.json",
    ]
    assert read_json(out / "temurin-release.json") == release


def test_zrk_pins_come_from_the_measured_commit(tmp_path):
    module = tmp_path / "harness"
    source = module / "zrk_build.py"
    patch = module / "third_party/zrk/closed-window.patch"
    patch.parent.mkdir(parents=True)
    source.write_text(
        "ZRK_REVISION = 'measured-revision'\nZRK_SOURCE = 'measured-source'\n"
        "DEPENDENCY_MANIFEST_SHA256 = 'dependencies'\nZIG_VERSION = 'compiler'\n"
        "ZIG_SHA256 = 'compiler-archive'\nTARGET = 'target'\nOPTIMIZATION = 'mode'\n"
        "BINARY_SHA256 = 'measured-binary'\nraise AssertionError('must never execute')\n"
    )
    (module / "measure.py").write_text("ZRK_VERSION = 'measured-version'")
    patch.write_bytes(b"measured patch")
    for args in (
        ["init", "-q"],
        ["add", "."],
        ["-c", "user.name=Test", "-c", "user.email=t@example.org", "commit", "-qm", "measured"],
    ):
        subprocess.run(["git", *args], cwd=tmp_path, check=True)
    source.write_text("raise AssertionError('publisher checkout')")
    patch.write_bytes(b"new patch")
    pins = benchmark_identity.measured_zrk_pins("HEAD", root=tmp_path)
    assert pins["binary_sha256"] == "measured-binary"
    assert pins["revision"] == "measured-revision"
    assert pins["zrk"] == "zrk measured-version"
    assert pins["patch_sha256"] == hashlib.sha256(b"measured patch").hexdigest()
