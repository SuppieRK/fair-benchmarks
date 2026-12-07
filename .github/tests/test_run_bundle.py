"""Public run package construction, validation and offline installation."""

import hashlib
import io
import json
import tarfile

import pytest

from harness.run_bundle import inspect_bundle


def make_archive(path, server, payload, **metadata):
    manifest = {
        "schema": 1,
        "server": server,
        "version": "1.0",
        "files": {name: hashlib.sha256(data).hexdigest() for name, data in payload.items()},
        **metadata,
    }
    with tarfile.open(path, "w:gz") as archive:
        for name, data in {"manifest.json": json.dumps(manifest).encode(), **payload}.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    return manifest


def test_inspect_validates_package_bytes_and_maven_order(tmp_path):
    path = tmp_path / "java.tar.gz"
    files = {"app.jar": b"app", "lib/z.jar": b"z", "lib/a.jar": b"a", "LICENSE": b"notice"}
    order = ["app.jar", "lib/z.jar", "lib/a.jar"]
    manifest = make_archive(
        path, "java/javalin", files, java_runtime_version="27+4", classpath=order
    )
    assert inspect_bundle(path, "java/javalin") == manifest
    hashes = {**manifest["files"], "app.jar": "0" * 64}
    make_archive(
        path,
        "java/javalin",
        files,
        java_runtime_version="27+4",
        classpath=order,
        **{"files": hashes},
    )
    with pytest.raises(ValueError, match="SHA-256"):
        inspect_bundle(path, "java/javalin")


def test_control_uses_separately_tracked_native_wheel_lock():
    from harness.runtime import Adapter
    from harness.submission import check_submission

    control = Adapter("python", "aiohttp-control")
    assert control.manifest.name == "requirements.lock"
    check_submission(control.directory, "python", manifest=control.manifest.name)
    assert (
        "efc21a454892828368b11c2c780de0ff8bc991f73f6b99c6b66e56205470929b"
        not in control.manifest.read_text()
    )


def test_offline_java_install_launches_the_packaged_classpath(tmp_path, monkeypatch):
    from harness.run_bundle import install_bundle
    from harness.runtime import Adapter, seal_prepared_build

    java_home = tmp_path / "jdk"
    java = java_home / "bin/java"
    java.parent.mkdir(parents=True)
    java.write_text(
        "#!/bin/sh\necho 'OpenJDK Runtime Environment Temurin-27.0.2+8 (build 27.0.2+8)'\n"
    )
    java.chmod(0o755)
    monkeypatch.setenv("PILOT_JAVA_HOME", str(java_home))
    path = tmp_path / "candidate.tar.gz"
    files = {"app.jar": b"app", "lib/z.jar": b"z", "lib/a.jar": b"a", "LICENSE": b"notice"}
    order = ["app.jar", "lib/z.jar", "lib/a.jar"]
    make_archive(path, "java/javalin", files, java_runtime_version="27+4", classpath=order)
    workspace = tmp_path / "installed"
    prepared = install_bundle(path, Adapter("java", "javalin"), workspace)
    assert prepared.command == [
        java,
        "-XX:+UseG1GC",
        "-cp",
        ":".join(str(workspace / "build" / p) for p in order),
        "bench.adapter.Main",
    ]
    assert seal_prepared_build(prepared, workspace)["build_sha256"]


def test_offline_installer_rejects_wheels_outside_package_lock(tmp_path):
    from harness.run_bundle import install_bundle, wheelhouse_digest
    from harness.runtime import Adapter

    files = {
        "app.py": b"",
        "LICENSE": b"notice",
        "wheels/aiohttp-1.0-py3-none-any.whl": b"unapproved",
        "requirements.lock": b"aiohttp==1.0 --hash=sha256:" + b"0" * 64 + b"\n",
    }
    digest = wheelhouse_digest(
        {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    )
    path = tmp_path / "control.tar.gz"
    make_archive(path, "python/aiohttp-control", files, wheelhouse_sha256=digest)
    with pytest.raises(ValueError, match="pinned wheel"):
        install_bundle(path, Adapter("python", "aiohttp-control"), tmp_path / "state")
    assert not (tmp_path / "state/build").exists()


def test_installer_rejects_universal_aiohttp_even_with_a_pinned_hash(tmp_path):
    from harness.run_bundle import install_bundle, wheelhouse_digest
    from harness.runtime import Adapter

    name = "wheels/aiohttp-1.0-py3-none-any.whl"
    files = {
        name: b"wheel",
        "requirements.lock": f"aiohttp==1.0 --hash=sha256:{hashlib.sha256(b'wheel').hexdigest()}\n".encode(),
        "LICENSE": b"notice",
        "app.py": b"",
    }
    path = tmp_path / "package.tar.gz"
    make_archive(
        path,
        "python/aiohttp",
        files,
        wheelhouse_sha256=wheelhouse_digest({name: hashlib.sha256(b"wheel").hexdigest()}),
    )
    with pytest.raises(ValueError, match="native"):
        install_bundle(path, Adapter("python", "aiohttp"), tmp_path / "state")


@pytest.mark.parametrize("name", ["../outside", "/tmp/secret", "wheels/../app.py", ".env"])
def test_inspection_rejects_nonpublic_or_unsafe_paths(tmp_path, name):
    path = tmp_path / "package.tar.gz"
    make_archive(path, "java/javalin", {name: b"content"})
    with pytest.raises(ValueError, match="package member"):
        inspect_bundle(path, "java/javalin")


def test_inspection_counts_manifest_entries_and_rejects_duplicate_null_manifest(tmp_path):
    path = tmp_path / "package.tar.gz"
    with tarfile.open(path, "w:gz") as archive:
        for _ in range(2):
            member = tarfile.TarInfo("manifest.json")
            member.size = 4
            archive.addfile(member, io.BytesIO(b"null"))
    with pytest.raises(ValueError, match="manifest|duplicate"):
        inspect_bundle(path, "java/javalin")


def test_inspection_rejects_links_and_oversized_members_before_reading_contents(tmp_path):
    import gzip

    path = tmp_path / "package.tar.gz"
    member = tarfile.TarInfo("app.jar")
    member.type = tarfile.SYMTYPE
    member.linkname = "/outside"
    path.write_bytes(gzip.compress(member.tobuf()))
    with pytest.raises(ValueError, match="package member"):
        inspect_bundle(path, "java/javalin")
    member.type = tarfile.REGTYPE
    member.size = 2**32
    path.write_bytes(gzip.compress(member.tobuf()))
    with pytest.raises(ValueError, match="size limit"):
        inspect_bundle(path, "java/javalin")
