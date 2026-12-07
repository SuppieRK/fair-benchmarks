"""Build adapters and check the artifacts that will actually be launched."""

import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from harness.jdk import check_java_version
from harness.submission import check_compiled_classes, check_submission

ROOT = Path(__file__).resolve().parents[1]
PYTHON_VERSION = (ROOT / ".python-version").read_text().strip()
JAVA_VERSION = "27"
MANIFESTS = {"java": "pom.xml", "python": "requirements.txt"}
SHARED_JAVA_MODULE = ("java", "common")
PYTHON_ENTRY = "app.py"
CONTROL_ADAPTER = "aiohttp-control"
CONTROL_ID = f"python/{CONTROL_ADAPTER}"


def require_python():
    if platform.python_implementation() != "CPython" or platform.python_version() != PYTHON_VERSION:
        raise ValueError(f"Use CPython {PYTHON_VERSION} for the benchmark harness.")
    if not __debug__:
        raise ValueError("Run the benchmark harness with Python assertions enabled.")


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def sha256_file(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def source_hashes(adapter, output):
    language = ROOT / adapter.language
    roots = (ROOT / "harness", ROOT / adapter.language / "common", adapter.directory)
    sources = [ROOT / ".python-version", ROOT / "requirements-test.txt"]
    sources += [entry for entry in language.iterdir() if entry.is_file()]
    for path in roots:
        sources.extend(
            file
            for file in path.rglob("*")
            if file.is_file()
            and not {"target", "__pycache__", "build"}.intersection(file.parts[len(ROOT.parts) :])
        )
    write_hash_manifest(output, ROOT, sources)


def hash_manifest_bytes(files):
    return "".join(f"{digest}  {name}\n" for name, digest in sorted(files.items())).encode()


def write_hash_manifest(output, root, files):
    output.write_bytes(
        hash_manifest_bytes(
            {file.relative_to(root).as_posix(): sha256_file(file) for file in files}
        )
    )


def logged_run(command, log, *, env=None, append=False):
    with log.open("ab" if append else "wb") as stream:
        result = subprocess.run(
            command, env=env, stdout=stream, stderr=subprocess.STDOUT, check=False
        )
    if result.returncode:
        last_lines = log.read_text(encoding="utf-8", errors="replace").splitlines()[-40:]
        raise RuntimeError(
            f"{command[0]} exited with {result.returncode}.\n" + "\n".join(last_lines)
        )


@dataclass(frozen=True)
class Adapter:
    language: str
    name: str

    def __post_init__(self):
        if (
            self.language not in MANIFESTS
            or not re.fullmatch(r"[a-z][a-z0-9-]*", self.name)
            or (self.language, self.name) == SHARED_JAVA_MODULE
        ):
            raise ValueError(f"Unknown adapter {self.language}/{self.name}")

    @property
    def directory(self):
        if self.language == "python" and self.name == CONTROL_ADAPTER:
            return ROOT / "controls/aiohttp"
        return ROOT / self.language / self.name

    @property
    def manifest(self):
        if (self.language, self.name) == ("python", CONTROL_ADAPTER):
            return self.directory / "requirements.lock"
        return self.directory / MANIFESTS[self.language]

    def prepare(self, workspace, *, dependencies_only=False):
        if not self.manifest.is_file():
            raise ValueError(f"Unknown adapter {self.language}/{self.name}")
        check_submission(self.directory, self.language, manifest=self.manifest.name)
        if self.language == "java":
            return prepare_java(self, workspace, dependencies_only)
        return prepare_python(self, workspace, dependencies_only)


@dataclass(frozen=True)
class PreparedAdapter:
    adapter: Adapter
    version: str
    command: list
    environment: dict

    def launch_command(self, context, *, coverage=False):
        if not coverage:
            return self.command
        if self.adapter.language == "java":
            if agent := self.environment.get("PILOT_JACOCO_AGENT"):
                option = f"-javaagent:{agent}=destfile={context / 'jacoco.exec'},append=true,includes=bench.*"
                return [self.command[0], option, *self.command[1:]]
        elif tools := self.environment.get("PILOT_PYTHON_COVERAGE"):
            return [
                self.command[0],
                "-I",
                ROOT / "harness/coverage-python.py",
                tools,
                context / ".coverage",
                self.adapter.directory / PYTHON_ENTRY,
            ]
        return self.command


def java_runtime():
    environment = os.environ.copy()
    for name in ("JDK_JAVA_OPTIONS", "JAVA_TOOL_OPTIONS", "_JAVA_OPTIONS", "CLASSPATH"):
        environment.pop(name, None)
    java_home = environment.get("PILOT_JAVA_HOME") or environment.get("JAVA_HOME")
    if not java_home:
        raise ValueError(f"Set JAVA_HOME to Linux Temurin {JAVA_VERSION}")
    java = Path(java_home) / "bin/java"
    environment["JAVA_HOME"] = java_home
    environment["PATH"] = f"{java.parent}{os.pathsep}{environment['PATH']}"
    version = subprocess.check_output(
        [java, "-version"], env=environment, stderr=subprocess.STDOUT, text=True
    )
    check_java_version(version)
    return java, version, environment


def prepare_java(adapter, workspace, dependencies_only):
    build = workspace / "build"
    evidence = workspace / "evidence"
    build.mkdir(parents=True, exist_ok=True)
    evidence.mkdir(parents=True, exist_ok=True)
    java, version, environment = java_runtime()
    maven = [
        "mvn",
        "-B",
        "-ntp",
        "-f",
        adapter.directory / "pom.xml",
        f"-Dbench.build.directory={build}",
    ]
    classpath_file = build / "runtime.classpath"
    graph_file = evidence / "runtime-dependencies.json"
    logged_run(
        [
            *maven,
            "dependency:build-classpath",
            "dependency:tree",
            "-DincludeScope=runtime",
            "-DoutputType=json",
            f"-Dmdep.outputFile={classpath_file}",
            f"-DoutputFile={graph_file}",
        ],
        evidence / "dependency-resolution.log",
        env=environment,
    )
    runtime_policy = read_json(ROOT / "java/runtime-policy.json")
    policy = runtime_policy["adapters"].get(adapter.name)
    if policy is None:
        raise ValueError(f"No Java runtime dependency policy for {adapter.name}")
    pins = runtime_policy["artifacts"]
    inventory = java_inventory(classpath_file, graph_file, policy, pins)
    (evidence / "runtime-artifacts.txt").write_text(inventory, encoding="utf-8")
    classes = build / "classes"
    if not dependencies_only:
        logged_run([*maven, "compile"], evidence / "build.log", env=environment)
        check_compiled_classes(classes)
        if java_inventory(classpath_file, graph_file, policy, pins) != inventory:
            raise ValueError("Runtime classpath inventory changed during the build")
        write_hash_manifest(
            evidence / "application-build.sha256",
            build,
            (file for file in classes.rglob("*") if file.is_file()),
        )
    flag = "-XX:+UseG1GC"
    # java_inventory has verified every resolved coordinate and version against this policy.
    coordinate = runtime_policy["frameworks"].get(adapter.name)
    if coordinate not in policy:
        raise ValueError(f"Specify a verified framework artifact for {adapter.name}")
    framework_version = policy[coordinate]
    classpath = os.pathsep.join((str(classes), classpath_file.read_text().strip()))
    write_json(
        evidence / "runtime-profile.json",
        {
            "language": "java",
            "version": version.rstrip(),
            "framework_version": framework_version,
            "flags": [flag],
            "spool_directory": "per launch",
        },
    )
    return PreparedAdapter(
        adapter,
        framework_version,
        [java, flag, "-cp", classpath, "bench.adapter.Main"],
        environment,
    )


def java_inventory(classpath_file, graph_file, policy, pins):
    jars = classpath_file.read_text().strip().split(os.pathsep)
    nodes = list(read_json(graph_file).get("children", []))
    present, matched, entries = set(), set(), []
    while nodes:
        artifact = nodes.pop()
        nodes.extend(artifact.get("children", []))
        coordinate, key, suffix = approved_java_artifact(artifact, policy)
        paths = [jar for jar in jars if Path(jar).as_posix().endswith(suffix)]
        if len(paths) != 1 or paths[0] in matched:
            raise ValueError(f"Dependency tree does not match the runtime classpath: {key}")
        path = paths[0]
        matched.add(path)
        present.add(coordinate)
        artifact_version = f"{coordinate}:{artifact['version']}"
        digest = sha256_file(Path(path))
        if pins.get(artifact_version) != digest:
            raise ValueError(f"SHA-256 differs from the pinned JAR: {artifact_version}")
        entries.append(f"{key}  {digest}\n")
    if len(matched) != len(jars):
        raise ValueError("Unexpected paths in the runtime classpath")
    if missing := policy.keys() - present:
        raise ValueError(f"Missing required runtime dependencies: {', '.join(sorted(missing))}")
    return "".join(sorted(entries))


def approved_java_artifact(artifact, policy):
    group, name = artifact["groupId"], artifact["artifactId"]
    coordinate = f"{group}:{name}"
    kind, classifier = artifact["type"], artifact.get("classifier") or ""
    version, scope = artifact["version"], artifact["scope"]
    key = f"{coordinate}:{kind}:{classifier}:{version}:{scope}"
    if forbidden_java_dependency(group, name):
        raise ValueError(f"Forbidden runtime dependency: {key}")
    if kind != "jar" or classifier or scope not in {"compile", "runtime"}:
        raise ValueError(f"Unapproved runtime artifact type, classifier or scope: {key}")
    if coordinate not in policy:
        raise ValueError(f"Unexpected runtime dependency: {key}")
    if version != policy[coordinate]:
        raise ValueError(
            f"Unapproved runtime dependency version: {key} (expected {policy[coordinate]})"
        )
    suffix = f"/{group.replace('.', '/')}/{name}/{version}/{name}-{version}.jar"
    return coordinate, key, suffix


def forbidden_java_dependency(group, name):
    return group in {
        "com.google.code.gson",
        "com.squareup.moshi",
        "io.cucumber",
        "com.fasterxml.jackson",
        "com.fasterxml.jackson.module",
        "com.fasterxml.jackson.datatype",
        "com.fasterxml.jackson.dataformat",
    } or (group == "com.fasterxml.jackson.core" and name in {"jackson-core", "jackson-databind"})


def python_pins(requirements):
    rows = requirements.read_text(encoding="utf-8").splitlines()
    pattern = r"([a-z0-9]+(?:-[a-z0-9]+)*==\d+(?:\.\d+)+)(?: --hash=sha256:[0-9a-f]{64})+"
    pins = {}
    for row in rows:
        if (pin := re.fullmatch(pattern, row)) is None:
            raise ValueError(f"Expected package==version and wheel SHA-256 pins in {requirements}")
        if pin[1] in pins:
            raise ValueError(f"Duplicate pinned wheel requirement {pin[1]}")
        pins[pin[1]] = set(row.split(" --hash=sha256:")[1:])
    if not pins:
        raise ValueError(f"Expected wheel pins in {requirements}")
    return pins


def prepare_python(adapter, workspace, dependencies_only):
    require_python()
    build = workspace / "build"
    evidence = workspace / "evidence"
    build.mkdir(parents=True, exist_ok=True)
    evidence.mkdir(parents=True, exist_ok=True)
    environment = os.environ.copy()
    environment.pop("AIOHTTP_NOSENDFILE", None)
    requirements = adapter.manifest
    pins = python_pins(requirements)
    venv = build / "venv"
    log = evidence / "dependency-resolution.log"
    logged_run([sys.executable, "-I", "-m", "venv", venv], log, env=environment)
    interpreter = venv / "bin/python"
    pip = [interpreter, "-Im", "pip", "--isolated", "--disable-pip-version-check"]
    report = evidence / "runtime-dependencies.json"
    logged_run(
        [
            *pip,
            "install",
            "--only-binary=:all:",
            "--no-deps",
            "--require-hashes",
            "--report",
            report,
            "--requirement",
            requirements,
        ],
        log,
        env=environment,
        append=True,
    )
    logged_run([*pip, "check"], log, env=environment, append=True)
    installed = json.loads(
        subprocess.check_output(
            [*pip, "list", "--exclude", "pip", "--format=json"], env=environment
        )
    )
    versions = {re.sub(r"[-_.]+", "-", item["name"].lower()): item["version"] for item in installed}
    framework = adapter.directory.name
    if framework not in versions:
        raise ValueError(f"{requirements} must install the framework package {framework!r}")
    installed_pins = [f"{name}=={version}" for name, version in versions.items()]
    if sorted(pins) != sorted(installed_pins):
        raise ValueError(
            f"Installed Python packages differ from the approved requirements: {installed_pins}"
        )
    entries = []
    for account in read_json(report)["install"]:
        digest = account["download_info"]["archive_info"]["hashes"].get("sha256", "")
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("Missing wheel SHA-256")
        metadata = account["metadata"]
        entries.append(f"{metadata['name']}=={metadata['version']}  {digest}\n")
    (evidence / "runtime-artifacts.txt").write_text("".join(sorted(entries)), encoding="utf-8")
    entry = build / PYTHON_ENTRY
    if not dependencies_only:
        shutil.copyfile(adapter.directory / PYTHON_ENTRY, entry)
        logged_run(
            [interpreter, "-Im", "py_compile", entry], evidence / "build.log", env=environment
        )
        write_hash_manifest(evidence / "application-build.sha256", build, (entry,))
    write_json(
        evidence / "runtime-profile.json",
        {
            "language": "python",
            "version": f"Python {PYTHON_VERSION}",
            "framework_version": versions[framework],
            "flags": ["-I"],
        },
    )
    return PreparedAdapter(adapter, versions[framework], [interpreter, "-I", entry], environment)


def prepared_files_digest(workspace, command, language):
    """Cover additions and replacements in the build tree and external runtime artifacts."""
    paths = [*workspace.joinpath("build").rglob("*"), *workspace.joinpath("evidence").rglob("*")]
    paths.append(Path(command[0]).resolve(strict=True))
    if language == "java":
        classpath = command[command.index("-cp") + 1]
        paths.extend(Path(path).resolve(strict=True) for path in classpath.split(os.pathsep)[1:])
    digest = hashlib.sha256()
    for path in sorted(set(paths)):
        if path.is_symlink():
            value = ["link", os.readlink(path)]
        elif path.is_file():
            value = ["file", sha256_file(path)]
        elif path.is_dir():
            value = ["directory"]
        else:
            raise ValueError(f"Unexpected file in prepared build: {path.name}")
        digest.update(json.dumps([os.fspath(path), *value]).encode() + b"\n")
    return digest.hexdigest()


def seal_prepared_build(prepared, workspace):
    command = [os.fspath(arg) for arg in prepared.command]
    launch = workspace / "launch.json"
    write_json(
        launch,
        {
            "language": prepared.adapter.language,
            "adapter": prepared.adapter.name,
            "version": prepared.version,
            "command": command,
            "files_sha256": prepared_files_digest(workspace, command, prepared.adapter.language),
        },
    )
    return {
        "build_sha256": sha256_file(workspace / "evidence/application-build.sha256"),
        "dependencies_sha256": sha256_file(workspace / "evidence/runtime-artifacts.txt"),
        "launch_sha256": sha256_file(launch),
    }


def reuse_prepared_build(adapter, workspace, descriptor):
    launch_path = workspace / "launch.json"
    if (
        sha256_file(launch_path) != descriptor["launch_sha256"]
        or sha256_file(workspace / "evidence/application-build.sha256")
        != descriptor["build_sha256"]
        or sha256_file(workspace / "evidence/runtime-artifacts.txt")
        != descriptor["dependencies_sha256"]
    ):
        raise ValueError("The prepared build metadata has changed")
    launch = read_json(launch_path)
    if (launch["language"], launch["adapter"]) != (adapter.language, adapter.name):
        raise ValueError("The prepared build belongs to another adapter")
    if launch["files_sha256"] != prepared_files_digest(
        workspace, launch["command"], adapter.language
    ):
        raise ValueError("The prepared build files have changed")
    return PreparedAdapter(adapter, launch["version"], launch["command"], {})
