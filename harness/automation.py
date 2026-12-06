"""Maintain the verifier toolchain and export test coverage in CI."""

import argparse
import json
import os
import platform
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import urlopen
from xml.etree import ElementTree

from harness.runtime import (
    CONTROL_ADAPTER,
    JAVA_VERSION,
    MANIFESTS,
    ROOT,
    SHARED_JAVA_MODULE,
    logged_run,
    require_python,
    sha256_file,
)

TEMURIN = "https://github.com/adoptium/temurin27-binaries/releases/download/jdk-27.0.1.1%2B4/"
JDK = {
    "x86_64": ("x64", "005e57ee860978acfeeff1be2b30f770664fe2b941e9b803c61c76992086d107"),
    "aarch64": ("aarch64", "fc6986815165fc9506eb6a01ace00942f5c91c993102355ab01cea3e2de9736d"),
}
JACOCO = "https://github.com/jacoco/jacoco/releases/download/v0.8.16/jacoco-0.8.16.zip"
JACOCO_SHA256 = "a7b90535b30a7159dab62d8db0b276ed1f7bc73b7c2354d314503cd34b9c00ba"
JACOCO_REPORT = "jacoco.xml"
STRACE = "https://snapshot.debian.org/archive/debian/20240211T000000Z/pool/main/s/strace/"
STRACE_PACKAGES = {
    "x86_64": ("amd64", "1942d086a6244a1a9643489d3b0aa604ac44b88991d6c69217a63a193671bd4f"),
    "aarch64": ("arm64", "751817724af91cb95df566a21a154f9a7dcdd938e700e5cb9a5a47eb19752ea2"),
}
JAVA_EXECUTABLE = "bin/java"
REQUIRED_JAVA_METHODS = {
    "bench/workload/Workloads": {
        "port",
        "loadCatalog",
        "ingest",
        "page",
        "download",
        "verifySignature",
        "documentId",
        "store",
    },
    "bench/workload/Rooms": {"open", "text", "binary", "closed"},
    "bench/workload/JsonCodecs": {"httpMapper"},
}


def release_asset(url, sha256, destination):
    for attempt in range(3):
        try:
            address = url if attempt == 0 else f"{url}?retry={secrets.token_hex(4)}"
            with urlopen(address, timeout=15) as response:
                if not response.url.startswith("https://"):
                    raise ValueError(f"Insecure release redirect from {url}")
                with destination.open("wb") as file:
                    shutil.copyfileobj(response, file, length=1024 * 1024)
            if sha256_file(destination) != sha256:
                raise ValueError(f"Incorrect SHA-256 for {url}")
            return
        except OSError:
            if attempt == 2:
                raise


def install_java(home):
    home = home.resolve()
    arch, digest = JDK[platform.machine()]
    archive = home.with_suffix(".tar.gz")
    filename = f"OpenJDK27U-jdk_{arch}_linux_hotspot_27.0.1.1_4.tar.gz"
    if not (home / JAVA_EXECUTABLE).exists():
        home.parent.mkdir(parents=True, exist_ok=True)
        release_asset(TEMURIN + filename, digest, archive)
        with tarfile.open(archive, "r:gz") as artifact:
            artifact.extractall(home.parent, filter="data")
        (home.parent / "jdk-27.0.1.1+4").rename(home)
        archive.unlink()
    found = subprocess.check_output(
        [home / JAVA_EXECUTABLE, "-version"], stderr=subprocess.STDOUT, text=True
    )
    if JAVA_VERSION not in found:
        raise ValueError(f"Expected JDK {JAVA_VERSION}. Got {found.strip()}")
    return home


def action_file(name, lines):
    with Path(os.environ[name]).open("a", encoding="utf-8") as file:
        file.write("\n".join(lines) + "\n")


def action_java():
    home = install_java(Path(os.environ["RUNNER_TEMP"]) / "temurin-27")
    action_file("GITHUB_ENV", [f"JAVA_HOME={home}", f"PILOT_JAVA_HOME={home}"])
    action_file("GITHUB_PATH", [str(home / "bin")])


def action_jacoco(tools):
    tools.mkdir(parents=True, exist_ok=True)
    archive = tools / "jacoco.zip"
    release_asset(JACOCO, JACOCO_SHA256, archive)
    with zipfile.ZipFile(archive) as distribution:
        for name in ("jacocoagent.jar", "jacococli.jar"):
            (tools / name).write_bytes(distribution.read(f"lib/{name}"))
    archive.unlink()
    action_file("GITHUB_ENV", [f"PILOT_JACOCO_AGENT={tools / 'jacocoagent.jar'}"])


def pip_install(*requirements):
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "--only-binary=:all:",
            "-q",
            *requirements,
        ],
        check=True,
    )


def install_strace(runner):
    arch, digest = STRACE_PACKAGES[platform.machine()]
    deb = runner / "strace.deb"
    home = runner / "strace"
    release_asset(f"{STRACE}strace_6.1-0.1_{arch}.deb", digest, deb)
    subprocess.run(["dpkg-deb", "--extract", deb, home], check=True)
    binary = home / "usr/bin/strace"
    subprocess.run([binary, "--version"], check=True)
    deb.unlink()
    return binary


def action_strace(runner):
    action_file("GITHUB_ENV", [f"PILOT_DOWNLOAD_TRACE={install_strace(runner)}"])


def test_tools():
    pip_install("--require-hashes", "-r", ROOT / "requirements-test.txt")


def install_coverage(tools):
    pip_install("--no-deps", "--target", tools, "coverage==7.17.5")


def reports_coverage():
    return os.environ.get("REPORT_COVERAGE") == "true"


def action_setup():
    require_python()
    java = os.environ["LANGUAGE"] == "java"
    runner = Path(os.environ["RUNNER_TEMP"])
    tools = runner / "coverage-tools"
    coverage = reports_coverage()
    with ThreadPoolExecutor() as pool:
        tasks = [pool.submit(test_tools), pool.submit(action_strace, runner)]
        if coverage:
            tasks.append(pool.submit(install_coverage, tools))
        if java:
            tasks.extend((pool.submit(action_java), pool.submit(action_jacoco, tools)))
        for task in tasks:
            task.result()
    if coverage and not java:
        action_file("GITHUB_ENV", [f"PILOT_PYTHON_COVERAGE={tools}"])


def coverage_command(runner, *args):
    profile = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(map(str, (runner / "coverage-tools", ROOT))),
        "COVERAGE_FILE": str(runner / "harness.coverage"),
    }
    subprocess.run([sys.executable, "-m", "coverage", *args], env=profile, check=True)


def cover_harness(runner, module, *args):
    if not reports_coverage():
        subprocess.run([sys.executable, "-m", module, *args], check=True)
        return
    coverage_command(
        runner, "run", "--include=harness/*", "--omit=harness/conformance/*", "-m", module, *args
    )


def action_verify():
    runner = Path(os.environ["RUNNER_TEMP"])
    language, adapter = os.environ["LANGUAGE"], os.environ["ADAPTER"]
    cover_harness(
        runner,
        "harness",
        "verify",
        "--ci",
        "--language",
        language,
        "--adapter",
        adapter,
        "--out",
        runner / "conformance" / adapter,
    )
    if language == "java":
        verify_java_methods(runner, verification_workspace(runner, adapter))


def action_harness_checks():
    require_python()
    runner = Path(os.environ["RUNNER_TEMP"])
    pip_install("-r", ROOT / "requirements-lint.txt")
    for args in (("check",), ("format", "--check")):
        subprocess.run(
            [sys.executable, "-m", "ruff", *args, "--no-cache", "harness", ".github", "python"],
            check=True,
        )
    test_tools()
    if reports_coverage():
        install_coverage(runner / "coverage-tools")
    cover_harness(runner, "pytest", "-q", "-p", "no:cacheprovider", ".github/tests")
    if not reports_coverage():
        return
    output = runner / "coverage-reports/python/harness-tools"
    output.mkdir(parents=True)
    coverage_command(runner, "xml", "-o", output / "harness.xml")


def verification_workspace(runner, adapter):
    (workspace,) = (runner / "conformance" / adapter).glob("verify-*")
    return workspace


def verify_java_methods(runner, workspace):
    context = workspace / "evidence/conformance"
    report = context / JACOCO_REPORT
    subprocess.run(
        [
            "java",
            "-jar",
            runner / "coverage-tools/jacococli.jar",
            "report",
            context / "jacoco.exec",
            "--classfiles",
            workspace / "build/classes",
            "--xml",
            report,
        ],
        check=True,
    )
    check_required_methods(report)
    print("Required shared Java methods passed")


def action_coverage():
    language, adapter = os.environ["LANGUAGE"], os.environ["ADAPTER"]
    runner = Path(os.environ["RUNNER_TEMP"])
    workspace = verification_workspace(runner, adapter)
    context = workspace / "evidence/conformance"
    output = runner / "coverage-reports" / language / adapter
    output.mkdir(parents=True)
    if language == "java":
        shutil.copyfile(context / JACOCO_REPORT, output / JACOCO_REPORT)
    else:
        prefix = [sys.executable, "-m", "coverage"]
        data = output / ".coverage"
        env = {**os.environ, "PYTHONPATH": os.environ["PILOT_PYTHON_COVERAGE"]}
        subprocess.run([*prefix, "combine", "--data-file", data, context], env=env, check=True)
        subprocess.run(
            [*prefix, "xml", "--data-file", data, "-o", output / "python.xml"], env=env, check=True
        )
    coverage_command(runner, "xml", "-o", output / "harness.xml")


def check_required_methods(path):
    executed = {
        (klass.attrib["name"], method.attrib["name"])
        for klass in ElementTree.parse(path).findall("./package/class")
        for method in klass.findall("method")
        if int(method.find("counter[@type='INSTRUCTION']").attrib["covered"]) > 0
    }
    missing = [
        f"{klass}.{method}"
        for klass, required in REQUIRED_JAVA_METHODS.items()
        for method in sorted(required)
        if (klass, method) not in executed
    ]
    if missing:
        raise ValueError(
            f"Conformance did not exercise these shared Java methods: {', '.join(missing)}"
        )


def sonar_compile():
    runner = Path(os.environ["RUNNER_TEMP"])
    poms = sorted((ROOT / "java").glob("*/pom.xml")) + [ROOT / "harness/gatling/pom.xml"]

    def compile_project(pom):
        project = pom.parent.name
        start = time.monotonic()
        logged_run(
            [
                "mvn",
                "-B",
                "-ntp",
                # Retry missing releases even if Maven cached an earlier miss.
                "-U",
                "-Daether.syncContext.named.factory=file-lock",
                "-Daether.syncContext.named.nameMapper=file-gav",
                "-f",
                pom,
                "compile",
                "dependency:copy-dependencies",
                "-DincludeScope=runtime",
                f"-DoutputDirectory={runner / 'sonar-libs' / project}",
            ],
            runner / f"sonar-{project}.log",
        )
        print(f"Compiled {project} in {time.monotonic() - start:.2f}s", flush=True)

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(compile_project, poms))


def adapter_matrix(root, changed=None):
    adapters = {
        (language, path.parent.name)
        for language, manifest in MANIFESTS.items()
        for path in (root / language).glob(f"*/{manifest}")
        if path.is_file() and (language, path.parent.name) != SHARED_JAVA_MODULE
    }
    if ("python", CONTROL_ADAPTER) in adapters:
        raise ValueError(f"python/{CONTROL_ADAPTER} is reserved for the frozen workload control")
    selected = set()
    for path in changed or ():
        parts = path.split("/")
        if path in {
            ".gitattributes",
            ".python-version",
            "requirements-test.txt",
            "compose.yaml",
            ".github/workflows/ci.yml",
        } or path.startswith(("harness/", "controls/", ".github/scripts/")):
            return matrix(adapters)
        if len(parts) < 2 or parts[0] not in MANIFESTS:
            continue
        key = tuple(parts[:2])
        selected.update(
            {key} if key in adapters else {item for item in adapters if item[0] == parts[0]}
        )
    return matrix(adapters if changed is None else selected)


def matrix(adapters):
    return {
        "include": [{"language": language, "adapter": name} for language, name in sorted(adapters)]
    }


def changed_paths(root):
    # Actions checks out the PR merge commit. Its first parent is the target branch.
    changes = subprocess.check_output(
        ["git", "-C", root, "diff", "--name-only", "--no-renames", "-z", "HEAD^1", "HEAD", "--"]
    )
    return [os.fsdecode(path) for path in changes.split(b"\0") if path]


def action_selection():
    paths = changed_paths(ROOT) if os.environ["GITHUB_EVENT_NAME"] == "pull_request" else None
    selected = json.dumps(adapter_matrix(ROOT, paths), separators=(",", ":"))
    workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    sonar = re.search(r"uses: SonarSource/sonarqube-scan-action@([a-f0-9]{40})\b", workflow)
    if sonar is None:
        raise ValueError("Expected a pinned SonarQube scan action in ci.yml")
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    action_file(
        "GITHUB_OUTPUT", [f"matrix={selected}", f"maven_month={month}", f"sonar={sonar[1]}"]
    )
    print(selected)


def docker_setup():
    require_python()
    subprocess.run(["apt-get", "update"], check=True)
    subprocess.run(
        ["apt-get", "install", "--yes", "--no-install-recommends", "strace=6.1-0.1"], check=True
    )
    shutil.rmtree("/var/lib/apt/lists")
    subprocess.run(["useradd", "--uid", "10001", "--create-home", "benchmark"], check=True)
    output = ROOT / "benchmark-results"
    output.mkdir(exist_ok=True)
    shutil.chown(output, user="benchmark", group="benchmark")
    test_tools()


def docker_java():
    home = Path("/opt/container-jdk")
    found = subprocess.check_output(
        [home / JAVA_EXECUTABLE, "-version"], stderr=subprocess.STDOUT, text=True
    )
    if JAVA_VERSION in found:
        Path("/opt/bench-jdk").symlink_to(home)
    else:
        install_java(Path("/opt/bench-jdk"))
    docker_setup()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    choices = {
        "setup-ci": action_setup,
        "verify-ci": action_verify,
        "coverage": action_coverage,
        "harness-checks": action_harness_checks,
        "select": action_selection,
        "setup-docker": docker_setup,
        "docker-java": docker_java,
        "setup-java": action_java,
        "sonar-compile": sonar_compile,
    }
    parser.add_argument("command", choices=choices)
    choices[parser.parse_args().command]()


if __name__ == "__main__":
    main()
