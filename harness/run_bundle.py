"""Portable, reproducible server packages built on the runner and installed offline."""

import argparse
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

from harness.jdk import BUILD_PATTERN, runtime_build
from harness.runtime import (
    CONTROL_ADAPTER,
    PYTHON_VERSION,
    ROOT,
    Adapter,
    PreparedAdapter,
    hash_manifest_bytes,
    java_runtime,
    python_pins,
    read_json,
    require_python,
    sha256_file,
    write_hash_manifest,
    write_json,
)

MAX_FILE = 64 * 1024 * 1024
MAX_BUNDLE = 256 * 1024 * 1024
MAX_FILES = 256
HEADER = tarfile.BLOCKSIZE
WHEEL = r"wheels/[A-Za-z0-9._+-]+\.whl"
LIB = r"lib/[A-Za-z0-9._+-]+\.jar"
APP_JAR = "app.jar"
REQUIREMENTS = "requirements.lock"
APP_PY = "app.py"
MANIFEST = "manifest.json"


def wheelhouse_digest(files):
    rows = (
        f"{files[name]}  {Path(name).name}\n"
        for name in sorted(files)
        if name.startswith("wheels/")
    )
    return hashlib.sha256("".join(rows).encode()).hexdigest()


def check_java_layout(manifest, files):
    jars = {name for name in files if re.fullmatch(LIB, name)}
    order = manifest.get("classpath")
    if (
        not jars
        or set(files) != {APP_JAR, "LICENSE", *jars}
        or not isinstance(order, list)
        or not all(isinstance(name, str) for name in order)
        or len(order) != len(jars) + 1
        or order[0] != APP_JAR
        or set(order[1:]) != jars
    ):
        raise ValueError("Invalid Java package classpath")
    if not isinstance(manifest.get("java_runtime_version"), str) or not re.fullmatch(
        BUILD_PATTERN, manifest["java_runtime_version"]
    ):
        raise ValueError("Invalid JDK release build")


def check_python_layout(manifest, files, server):
    wheels = {name for name in files if re.fullmatch(WHEEL, name)}
    required = {"LICENSE", REQUIREMENTS, *wheels}
    if server != "conformance":
        required.add(APP_PY)
    if (
        not wheels
        or files.keys() != required
        or manifest.get("wheelhouse_sha256") != wheelhouse_digest(files)
    ):
        raise ValueError("Invalid Python package layout or wheelhouse SHA-256")


def validate_manifest(manifest, server, files):
    if (
        not isinstance(manifest, dict)
        or manifest.get("server") != server
        or type(manifest.get("schema")) is not int
        or manifest["schema"] != 1
    ):
        raise ValueError(f"Expected a schema-1 package for {server}")
    if manifest.get("files") != files:
        raise ValueError("Package file list or SHA-256 mismatch")
    version = manifest.get("version")
    if not isinstance(version, str) or not re.fullmatch(r"[a-zA-Z0-9._+-]{1,128}", version):
        raise ValueError("Invalid package version")
    fields = {"server", "schema", "files", "version"}
    if server.startswith("java/"):
        check_java_layout(manifest, files)
        fields.update({"classpath", "java_runtime_version"})
    else:
        check_python_layout(manifest, files, server)
        fields.add("wheelhouse_sha256")
    if set(manifest) != fields:
        raise ValueError("Unexpected package metadata")


def public_member(header, seen):
    if len(header) != HEADER:
        raise ValueError("Truncated package")
    try:
        entry = tarfile.TarInfo.frombuf(header, "ascii", "strict")
    except (tarfile.HeaderError, UnicodeError) as error:
        raise ValueError("Invalid package header") from error
    name = entry.name
    if (
        entry.type != tarfile.REGTYPE
        or name in seen
        or not (
            name in {MANIFEST, "LICENSE", APP_JAR, APP_PY, REQUIREMENTS}
            or re.fullmatch(LIB, name)
            or re.fullmatch(WHEEL, name)
        )
    ):
        raise ValueError(f"Unexpected or duplicate package member {name!r}")
    return entry


def member_data(stream, entry):
    data = stream.read(entry.size)
    if len(data) != entry.size or stream.read(-entry.size % HEADER) != bytes(-entry.size % HEADER):
        raise ValueError("Truncated or malformed package member")
    return data


def bundle_members(stream):
    seen = set()
    total = 0
    # Read regular USTAR headers directly. Extended headers, sparse files and links
    # have no place in this format and must never direct filesystem operations.
    while (header := stream.read(HEADER)) != bytes(HEADER):
        entry = public_member(header, seen)
        name = entry.name
        seen.add(name)
        total += entry.size
        limit = 1024 * 1024 if name == MANIFEST else MAX_FILE
        if not 0 <= entry.size <= limit or total > MAX_BUNDLE or len(seen) > MAX_FILES + 1:
            raise ValueError("Package exceeds the size limit")
        yield name, member_data(stream, entry)
    padding = stream.read(tarfile.RECORDSIZE + 1)
    if len(padding) < HEADER or len(padding) > tarfile.RECORDSIZE or any(padding):
        raise ValueError("Invalid package terminator")


def read_bundle(path, server, destination=None):
    if server != "conformance":
        Adapter(*server.split("/", 1))
    if path.stat().st_size > MAX_BUNDLE:
        raise ValueError("Package exceeds the size limit")
    files = {}
    manifest = None
    with gzip.open(path, "rb") as stream:
        for name, data in bundle_members(stream):
            if name == MANIFEST:
                manifest = json.loads(data)
                if not isinstance(manifest, dict):
                    raise ValueError("Invalid package manifest")
            else:
                files[name] = hashlib.sha256(data).hexdigest()
                if destination is not None:
                    file = destination / name
                    file.parent.mkdir(parents=True, exist_ok=True)
                    with file.open("xb") as output:
                        output.write(data)
    validate_manifest(manifest, server, files)
    return manifest


def installed_build_identity(manifest):
    files = manifest["files"]
    if "classpath" in manifest:
        application, *dependencies = manifest["classpath"]
    else:
        application = APP_PY
        dependencies = [name for name in files if name.startswith("wheels/")]
    return {
        label: hashlib.sha256(
            hash_manifest_bytes({name: files[name] for name in names})
        ).hexdigest()
        for label, names in (("build_sha256", [application]), ("dependencies_sha256", dependencies))
    }


def inspect_bundle(path, server):
    """Check all archive bytes and return the validated public manifest."""
    return read_bundle(Path(path), server)


def install_bundle(path, adapter, workspace):
    """Install verified public inputs for this adapter into a fresh private workspace."""
    workspace = Path(workspace).absolute()
    workspace.mkdir(parents=True, exist_ok=True)
    build = workspace / "build"
    evidence = workspace / "evidence"
    build.mkdir()
    try:
        evidence.mkdir()
    except BaseException:
        build.rmdir()
        raise
    try:
        manifest = read_bundle(path, f"{adapter.language}/{adapter.name}", build)
        version = manifest["version"]
        package = {"package_sha256": sha256_file(path)}
        if adapter.language == "java":
            java, runtime, _ = java_runtime()
            jars = [build / name for name in manifest["classpath"]]
            flags = ["-XX:+UseG1GC"]
            command = [java, *flags, "-cp", os.pathsep.join(map(str, jars)), "bench.adapter.Main"]
            dependencies = jars[1:]
            application = jars[0]
        else:
            interpreter = install_wheels(build, build / "venv")
            application = build / APP_PY
            flags = ["-I"]
            command = [interpreter, *flags, application]
            runtime = f"Python {PYTHON_VERSION}"
            dependencies = sorted((build / "wheels").iterdir())
            package["wheelhouse_sha256"] = manifest["wheelhouse_sha256"]
            check_python_runtime(interpreter, adapter, version)
        write_json(evidence / "bundle.json", package)
        write_json(
            evidence / "runtime-profile.json",
            {
                "language": adapter.language,
                "framework_version": version,
                "version": runtime.strip(),
                "flags": flags,
            },
        )
        write_hash_manifest(evidence / "application-build.sha256", build, [application])
        write_hash_manifest(evidence / "runtime-artifacts.txt", build, dependencies)
        return PreparedAdapter(adapter, version, command, {})
    except BaseException:
        shutil.rmtree(build)
        shutil.rmtree(evidence)
        raise


def wheel_pin(wheel):
    name, version, *_ = wheel.name.split("-")
    return f"{name.replace('_', '-').lower()}=={version}"


def check_wheel_profile(wheel):
    name = wheel.name.split("-")[0]
    if name in {"aiohttp", "multidict", "propcache", "yarl"}:
        tag = f"cp{sys.version_info.major}{sys.version_info.minor}"
        if f"-{tag}-{tag}-manylinux" not in wheel.name:
            raise ValueError(f"{name} requires its native CPython Linux wheel")
    elif name == "frozenlist" and not wheel.name.endswith("-py3-none-any.whl"):
        raise ValueError("frozenlist requires the pinned universal wheel")


def install_wheels(directory, venv):
    require_python()
    wheels = sorted((directory / "wheels").iterdir())
    # Only ordinary exact pins with SHA-256 are allowed, even if an input archive
    # supplies a requirements file containing a remote URL or a pip directive.
    approved = python_pins(directory / REQUIREMENTS)
    for wheel in wheels:
        if sha256_file(wheel) not in approved.pop(wheel_pin(wheel), set()):
            raise ValueError(f"Unmatched pinned wheel {wheel.name}")
        check_wheel_profile(wheel)
    if approved:
        raise ValueError("Missing pinned wheel")
    subprocess.run([sys.executable, "-Im", "venv", venv], check=True)
    interpreter = venv / "bin/python"
    pip = [interpreter, "-Im", "pip", "--isolated", "--disable-pip-version-check"]
    environment = {"PATH": os.defpath, "PIP_CONFIG_FILE": os.devnull}
    subprocess.run(
        [
            *pip,
            "install",
            "--no-cache-dir",
            "--no-index",
            "--only-binary=:all:",
            "--no-deps",
            "--require-hashes",
            "--find-links",
            directory / "wheels",
            "-r",
            directory / REQUIREMENTS,
        ],
        check=True,
        env=environment,
        stdout=subprocess.DEVNULL,
    )
    subprocess.run([*pip, "check"], check=True, env=environment, stdout=subprocess.DEVNULL)
    installed = json.loads(
        subprocess.check_output(
            [*pip, "list", "--exclude", "pip", "--format=json"], env=environment
        )
    )
    installed_pins = {
        f"{item['name'].lower().replace('_', '-')}=={item['version']}" for item in installed
    }
    if installed_pins != {wheel_pin(wheel) for wheel in wheels}:
        raise ValueError("Installed packages differ from the package wheelhouse")
    return interpreter


def check_python_runtime(interpreter, adapter, version):
    framework = "aiohttp" if adapter.name == "aiohttp-control" else adapter.name
    check = """
import sys
from importlib.metadata import version
if version(sys.argv[1]) != sys.argv[2]:
    raise ValueError("Installed framework version differs from the package manifest")
"""
    if framework == "aiohttp":
        check += """
from importlib.machinery import EXTENSION_SUFFIXES
from aiohttp import http_parser, _http_parser
if not _http_parser.__file__.endswith(tuple(EXTENSION_SUFFIXES)) or http_parser.HttpRequestParser is not _http_parser.HttpRequestParser:
    raise ValueError("The installed aiohttp request parser must use the native extension")
"""
    subprocess.run(
        [interpreter, "-I", "-c", check, framework, version], check=True, env={"PATH": os.defpath}
    )


def install_conformance(path, workspace):
    """Return the CPython interpreter with this package's pinned conformance tools."""
    workspace = Path(workspace).absolute()
    workspace.mkdir(parents=True, exist_ok=True)
    venv = workspace / "venv"
    venv.mkdir()
    try:
        with tempfile.TemporaryDirectory(dir=workspace) as temp:
            directory = Path(temp)
            manifest = read_bundle(path, "conformance", directory)
            if manifest["version"] != PYTHON_VERSION:
                raise ValueError("Conformance package requires a different Python version")
            return install_wheels(directory, venv)
    except BaseException:
        shutil.rmtree(venv)
        raise


def write_package(path, server, version, files, **profile):
    hashes = {name: sha256_file(file) for name, file in sorted(files.items())}
    if not server.startswith("java/"):
        profile["wheelhouse_sha256"] = wheelhouse_digest(hashes)
    manifest = {"schema": 1, "server": server, "version": version, "files": hashes, **profile}
    validate_manifest(manifest, server, hashes)
    metadata = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode()
    with (
        path.open("wb") as file,
        gzip.GzipFile(filename="", fileobj=file, mode="wb", mtime=0) as compressed,
        tarfile.open(fileobj=compressed, mode="w|", format=tarfile.USTAR_FORMAT) as archive,
    ):
        info = tarfile.TarInfo(MANIFEST)
        info.size = len(metadata)
        archive.addfile(info, io.BytesIO(metadata))
        for name in sorted(files):
            info = tarfile.TarInfo(name)
            info.size = files[name].stat().st_size
            with files[name].open("rb") as source:
                archive.addfile(info, source)
    inspect_bundle(path, server)


def package_java(adapter, path, scratch):
    prepared = adapter.prepare(scratch)
    classes, *jars = map(
        Path, prepared.command[prepared.command.index("-cp") + 1].split(os.pathsep)
    )
    jar = scratch / APP_JAR
    with zipfile.ZipFile(jar, "w") as archive:
        for entry in sorted(classes.rglob("*")):
            name = entry.relative_to(classes).as_posix()
            if entry.is_dir():
                archive.writestr(zipfile.ZipInfo(name + "/"), b"")
            elif name == "logback.xml" or (
                name.startswith(("bench/adapter/", "bench/workload/")) and name.endswith(".class")
            ):
                archive.writestr(zipfile.ZipInfo(name), entry.read_bytes())
            else:
                raise ValueError(f"Unexpected compiled application resource {name}")
    files = {APP_JAR: jar, "LICENSE": ROOT / "LICENSE"}
    classpath = [APP_JAR]
    for dependency in jars:
        name = f"lib/{dependency.name}"
        if name in files:
            raise ValueError(f"Repeated runtime JAR basename {dependency.name}")
        files[name] = dependency
        classpath.append(name)
    write_package(
        path,
        f"java/{adapter.name}",
        prepared.version,
        files,
        classpath=classpath,
        java_runtime_version=runtime_build(
            read_json(scratch / "evidence/runtime-profile.json")["version"]
        ),
    )


def package_python(adapter, path, scratch):
    from harness.submission import check_submission

    wheels = scratch / "wheels"
    wheels.mkdir(parents=True)
    if adapter:
        check_submission(adapter.directory, adapter.language, manifest=adapter.manifest.name)
        requirements = adapter.manifest
        python_pins(requirements)
    else:
        requirements = ROOT / "requirements-test.txt"
    subprocess.run(
        [
            sys.executable,
            "-Im",
            "pip",
            "--isolated",
            "--disable-pip-version-check",
            "download",
            "--only-binary=:all:",
            "--no-deps",
            "--require-hashes",
            "-r",
            requirements,
            "-d",
            wheels,
        ],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    files = {"LICENSE": ROOT / "LICENSE"}
    pins = {}
    for wheel in sorted(wheels.iterdir()):
        check_wheel_profile(wheel)
        if not re.fullmatch(WHEEL, f"wheels/{wheel.name}"):
            raise ValueError("Expected an approved wheel")
        name, version = wheel_pin(wheel).split("==")
        if name in pins:
            raise ValueError(f"Multiple wheels for {name}")
        pins[name] = (version, sha256_file(wheel))
        files[f"wheels/{wheel.name}"] = wheel
    lock = scratch / REQUIREMENTS
    lock.write_text(
        "".join(
            f"{name}=={version} --hash=sha256:{digest}\n"
            for name, (version, digest) in sorted(pins.items())
        )
    )
    files[REQUIREMENTS] = lock
    if adapter:
        files[APP_PY] = adapter.directory / APP_PY
        framework = adapter.directory.name
        if framework not in pins:
            raise ValueError(f"Expected a pinned wheel for {framework}")
        version, _ = pins[framework]
        server = f"python/{adapter.name}"
    else:
        server, version = "conformance", PYTHON_VERSION
    write_package(path, server, version, files)


def build_bundles(server, out):
    """Build the selected submission, the independent control and conformance tools."""
    require_python()
    candidate = Adapter(*server.split("/", 1))
    control = Adapter("python", CONTROL_ADAPTER)
    if candidate == control:
        raise ValueError("Select a ranked submission as the candidate")
    out = Path(out).absolute()
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out) as temp:
        stage = Path(temp)
        for label, adapter in (
            ("candidate", candidate),
            ("control", control),
            ("conformance", None),
        ):
            build = package_java if adapter and adapter.language == "java" else package_python
            build(adapter, stage / f"{label}.tar.gz", stage / label)
        for file in sorted(stage.glob("*.tar.gz")):
            file.replace(out / file.name)


def check_installed(server, contents, workspace):
    from harness.probes import complete_routes
    from harness.verify import SCENARIOS, run_checks, verification_target

    adapter = Adapter(*server.split("/", 1))
    workspace = Path(workspace)
    prepared = install_bundle(Path(contents), adapter, workspace)
    target = verification_target(prepared, workspace / "fixtures", workspace / "conformance")
    with target.running():
        if run_checks(("startup", *SCENARIOS), target=target):
            raise ValueError(f"Packaged {server} failed conformance")
        complete_routes(target)


def smoke_bundles(server, out):
    with tempfile.TemporaryDirectory() as temp:
        workspace = Path(temp)
        interpreter = install_conformance(out / "conformance.tar.gz", workspace / "conformance")
        for label, identity in (("candidate", server), ("control", f"python/{CONTROL_ADAPTER}")):
            subprocess.run(
                [
                    interpreter,
                    "-I",
                    "-c",
                    "import sys; sys.path.insert(0,sys.argv[1]); "
                    "from harness.run_bundle import check_installed; check_installed(*sys.argv[2:])",
                    ROOT,
                    identity,
                    out.absolute() / f"{label}.tar.gz",
                    workspace / label,
                ],
                check=True,
            )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument(
        "--smoke", action="store_true", help="Run full conformance on already built packages"
    )
    args = parser.parse_args()
    if args.smoke:
        smoke_bundles(args.server, args.out)
    else:
        build_bundles(args.server, args.out)


if __name__ == "__main__":
    main()
