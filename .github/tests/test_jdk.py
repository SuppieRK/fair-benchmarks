"""Major-version policy and verification of the JDK bytes actually launched."""

import hashlib
import io
import tarfile

import pytest

from harness import jdk


@pytest.mark.parametrize("version", ["27+36", "27.0.1.1+4", "27.0.3+8"])
def test_accepts_temurin_patches_within_the_major(version):
    assert (
        jdk.runtime_build(f"OpenJDK Runtime Environment Temurin-{version} (build {version})")
        == version
    )


@pytest.mark.parametrize("version", ["26+27", "127.1+27", "27-ea+14"])
def test_rejects_other_java_releases(version):
    with pytest.raises(ValueError):
        jdk.check_java_version(f"OpenJDK Runtime Environment Temurin-{version} (build {version})")


def test_cache_and_installed_runtime_are_checked_before_reuse(tmp_path):
    build = "27.0.3+8"
    archive = tmp_path / "jdk.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        member = tarfile.TarInfo(f"jdk-{build}/bin/java")
        member.size = 4
        tar.addfile(member, io.BytesIO(b"java"))
    sha = hashlib.sha256(archive.read_bytes()).hexdigest()
    release = {"build": build, "major": 27, "packages": {jdk.platform.machine(): {"sha256": sha}}}
    home = jdk.install_archive(archive, tmp_path / "runtime", release)
    jdk.verify_installed_java(home, archive, release)
    (home / "bin/java").write_bytes(b"evil")
    with pytest.raises(ValueError, match="differs"):
        jdk.verify_installed_java(home, archive, release)
    archive.write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="checksum"):
        jdk.install_archive(archive, tmp_path / "new", release)


def test_release_metadata_can_only_select_the_reported_temurin_build(tmp_path, monkeypatch):
    from harness import automation

    origin = "https://github.com/adoptium/temurin27-binaries/releases/download"
    package = {
        "url": f"{origin}/jdk-27.0.3%2B8/OpenJDK27U-jdk_x64_linux_hotspot_27.0.3_8.tar.gz",
        "sha256": "a" * 64,
    }
    release = {"build": "27.0.3+8", "major": 27, "packages": {"x86_64": package}}
    fetched = []
    monkeypatch.setattr(jdk.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(automation, "release_asset", lambda *args: fetched.append(args))
    archive = tmp_path / "jdk.tar.gz"
    jdk.fetch_archive(release, archive)
    assert fetched == [(package["url"], package["sha256"], archive)]
    package["url"] = package["url"].replace("27.0.3_8", "27.0.2_7")
    with pytest.raises(ValueError, match="asset"):
        jdk.fetch_archive(release, archive)
    assert len(fetched) == 1
