"""Resolve a Temurin 27 GA release once and verify its archives before use."""

import argparse
import hashlib
import json
import os
import platform
import re
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import Request, urlopen

MAJOR = 27
BUILD_PATTERN = r"27(?:\.\d+)*\+\d+"
ARCHITECTURES = {"x64": "x86_64", "aarch64": "aarch64"}
RELEASES = (
    "https://api.adoptium.net/v3/assets/feature_releases/27/ga"
    "?heap_size=normal&image_type=jdk&jvm_impl=hotspot&os=linux&vendor=eclipse&page_size=1"
)


def runtime_build(output):
    match = re.search(rf"Runtime Environment Temurin-({BUILD_PATTERN}) \(build \1\)", output)
    if not match:
        raise ValueError(f"Expected a Temurin {MAJOR} GA runtime, got {output.strip()}")
    return match[1]


def check_java_version(output):
    return runtime_build(output)


def resolve_release():
    request = Request(
        RELEASES, headers={"User-Agent": "fair-benchmarks", "Accept": "application/json"}
    )
    with urlopen(request, timeout=30) as response:
        [release] = json.load(response)
    build = release["version_data"]["openjdk_version"]
    if release["release_type"] != "ga" or not re.fullmatch(BUILD_PATTERN, build):
        raise ValueError("Unexpected Temurin release")
    packages = {
        ARCHITECTURES[binary["architecture"]]: {
            "url": binary["package"]["link"],
            "sha256": binary["package"]["checksum"],
        }
        for binary in release["binaries"]
        if binary["architecture"] in ARCHITECTURES
    }
    if set(packages) != set(ARCHITECTURES.values()):
        raise ValueError("Temurin release is missing a target architecture")
    return {"build": build, "major": MAJOR, "packages": packages}


def current_release():
    name = os.environ.get("BENCHMARK_JDK_RELEASE_FILE")
    return json.loads(Path(name).read_bytes()) if name else resolve_release()


def archive_digest(release):
    if release["major"] != MAJOR or not re.fullmatch(BUILD_PATTERN, release["build"]):
        raise ValueError("Incompatible Temurin release")
    digest = release["packages"][platform.machine()]["sha256"]
    if not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError("Invalid upstream Temurin checksum")
    return digest


def fetch_archive(release, path):
    from harness.automation import release_asset

    url = release["packages"][platform.machine()]["url"]
    if not url.startswith("https://github.com/adoptium/temurin27-binaries/releases/download/"):
        raise ValueError("Unexpected Temurin download origin")
    release_asset(url, archive_digest(release), path)


def verify_archive(archive, release):
    with archive.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != archive_digest(release):
            raise ValueError("Invalid Temurin archive checksum")


def matches_member(path, member, artifact):
    if member.issym():
        return path.is_symlink() and os.readlink(path) == member.linkname
    if path.is_symlink():
        return False
    if member.isdir():
        return path.is_dir()
    if not member.isfile() or not path.is_file():
        return False
    with path.open("rb") as actual, artifact.extractfile(member) as expected:
        return (
            hashlib.file_digest(actual, "sha256").digest()
            == hashlib.file_digest(expected, "sha256").digest()
        )


def verify_installed_java(home, archive, release):
    verify_archive(archive, release)
    remaining = set(home.rglob("*"))
    with tarfile.open(archive, "r|gz") as artifact:
        for member in artifact:
            path = home / Path(member.name).relative_to(f"jdk-{release['build']}")
            if not matches_member(path, member, artifact):
                raise ValueError(
                    f"Installed Temurin file differs from verified archive: {path.name}"
                )
            remaining.discard(path)
            remaining.difference_update(path.parents)
    if remaining:
        raise ValueError("Unrecognized files in installed Temurin runtime")


def install_archive(archive, home, release):
    if home.exists():
        verify_installed_java(home, archive, release)
    else:
        verify_archive(archive, release)
        home.parent.mkdir(exist_ok=True, parents=True)
        with TemporaryDirectory(dir=home.parent) as temp, tarfile.open(archive, "r:gz") as tar:
            tar.extractall(temp, filter="data")
            (Path(temp) / f"jdk-{release['build']}").rename(home)
    return home


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("resolve").add_argument("--out", type=Path, required=True)
    archive = commands.add_parser("archive")
    archive.add_argument("--release", type=Path, required=True)
    archive.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "resolve":
        args.out.write_text(json.dumps(resolve_release(), sort_keys=True) + "\n")
    else:
        fetch_archive(json.loads(args.release.read_bytes()), args.out)


if __name__ == "__main__":
    main()
