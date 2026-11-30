"""Maintain the verifier toolchain and export test coverage in CI."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import platform
import secrets
import shutil
import subprocess
import sys
import tarfile
from urllib.request import urlopen
import zipfile

from harness.runtime import JAVA_VERSION, MANIFESTS, ROOT, logged_run, require_python, sha256_file

TEMURIN = "https://github.com/adoptium/temurin27-binaries/releases/download/jdk-27.0.1.1%2B4/"
JDK = {
    "x86_64": ("x64", "005e57ee860978acfeeff1be2b30f770664fe2b941e9b803c61c76992086d107"),
    "aarch64": ("aarch64", "fc6986815165fc9506eb6a01ace00942f5c91c993102355ab01cea3e2de9736d"),
}
JACOCO = "https://github.com/jacoco/jacoco/releases/download/v0.8.16/jacoco-0.8.16.zip"
JACOCO_SHA256 = "a7b90535b30a7159dab62d8db0b276ed1f7bc73b7c2354d314503cd34b9c00ba"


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
    if not (home / "bin/java").exists():
        home.parent.mkdir(parents=True, exist_ok=True)
        release_asset(TEMURIN + filename, digest, archive)
        with tarfile.open(archive, "r:gz") as artifact:
            artifact.extractall(home.parent, filter="data")
        (home.parent / "jdk-27.0.1.1+4").rename(home)
        archive.unlink()
    found = subprocess.check_output([home / "bin/java", "-version"], stderr=subprocess.STDOUT, text=True)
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


def test_tools():
    subprocess.run([sys.executable, "-m", "pip", "install", "--disable-pip-version-check",
                    "--only-binary=:all:", "-q", "-r", ROOT / "requirements-test.txt"], check=True)


def action_python_coverage(tools):
    subprocess.run([sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--only-binary=:all:",
                    "--no-deps", "-q", "--target", tools, "coverage==7.17.5"], check=True)
    action_file("GITHUB_ENV", [f"PILOT_PYTHON_COVERAGE={tools}"])


def action_setup():
    require_python()
    java = os.environ["LANGUAGE"] == "java"
    tools = Path(os.environ["RUNNER_TEMP"]) / "coverage-tools"
    with ThreadPoolExecutor(3) as pool:
        tasks = [pool.submit(test_tools)]
        if java:
            tasks.append(pool.submit(action_java))
            tasks.append(pool.submit(action_jacoco, tools))
        else:
            tasks.append(pool.submit(action_python_coverage, tools))
        for task in tasks:
            task.result()


def action_coverage():
    language, adapter = os.environ["LANGUAGE"], os.environ["ADAPTER"]
    runner = Path(os.environ["RUNNER_TEMP"])
    results = list((runner / "conformance" / adapter).glob("verify-*"))
    workspace, = results
    context = workspace / "evidence/conformance"
    output = runner / "coverage-reports" / language / adapter
    output.mkdir(parents=True)
    if language == "java":
        subprocess.run(["java", "-jar", runner / "coverage-tools/jacococli.jar", "report",
                        context / "jacoco.exec", "--classfiles", workspace / "build/classes",
                        "--xml", output / "jacoco.xml"], check=True)
    else:
        prefix = [sys.executable, "-m", "coverage"]
        data = output / ".coverage"
        env = {**os.environ, "PYTHONPATH": os.environ["PILOT_PYTHON_COVERAGE"]}
        subprocess.run([*prefix, "combine", "--data-file", data, context], env=env, check=True)
        subprocess.run([*prefix, "xml", "--data-file", data, "-o", output / "python.xml"], env=env, check=True)


def sonar_compile():
    runner = Path(os.environ["RUNNER_TEMP"])
    poms = sorted((ROOT / "java").glob("*/pom.xml")) + [ROOT / "harness/gatling/pom.xml"]
    for pom in poms:
        logged_run(["mvn", "-B", "-ntp", "-f", pom, "compile", "dependency:copy-dependencies",
                    "-DincludeScope=runtime", f"-DoutputDirectory={runner / 'sonar-libs'}"],
                   runner / "sonar-build.log", append=True)


def adapter_matrix(root, changed=None):
    adapters = {
        (language, path.parent.name) for language, manifest in MANIFESTS.items()
        for path in (root / language).glob(f"*/{manifest}") if path.is_file()
    }
    selected = set()
    for path in changed or ():
        parts = path.split("/")
        if (path in {"bench", ".gitattributes", ".python-version", "requirements-test.txt", ".github/workflows/ci.yml"}
                or path.startswith(("harness/", ".github/scripts/"))):
            return matrix(adapters)
        if len(parts) < 2 or parts[0] not in MANIFESTS:
            continue
        key = tuple(parts[:2])
        selected.update({key} if key in adapters else {item for item in adapters if item[0] == parts[0]})
    return matrix(adapters if changed is None else selected)


def matrix(adapters):
    return {"include": [{"language": language, "adapter": name} for language, name in sorted(adapters)]}


def changed_paths(root, base, head):
    git = ["git", "-C", root]
    merge_base = subprocess.check_output([*git, "merge-base", base, head], text=True).strip()
    changes = subprocess.check_output([*git, "diff", "--name-only", "--no-renames", "-z", merge_base, head, "--"])
    return [os.fsdecode(path) for path in changes.split(b"\0") if path]


def action_selection():
    paths = None
    if os.environ["GITHUB_EVENT_NAME"] == "pull_request":
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())["pull_request"]
        paths = changed_paths(ROOT, event["base"]["sha"], event["head"]["sha"])
    selected = json.dumps(adapter_matrix(ROOT, paths), separators=(",", ":"))
    action_file("GITHUB_OUTPUT", [f"matrix={selected}"])
    print(selected)


def docker_setup():
    require_python()
    subprocess.run(["apt-get", "update"], check=True)
    subprocess.run(["apt-get", "install", "--yes", "--no-install-recommends", "strace=6.1-0.1"], check=True)
    shutil.rmtree("/var/lib/apt/lists")
    subprocess.run(["useradd", "--uid", "10001", "--create-home", "benchmark"], check=True)
    output = ROOT / "benchmark-results"
    output.mkdir(exist_ok=True)
    shutil.chown(output, user="benchmark", group="benchmark")
    test_tools()


def docker_java():
    home = Path("/opt/container-jdk")
    found = subprocess.check_output([home / "bin/java", "-version"], stderr=subprocess.STDOUT, text=True)
    if JAVA_VERSION in found:
        Path("/opt/bench-jdk").symlink_to(home)
    else:
        install_java(Path("/opt/bench-jdk"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    choices = {"setup-ci": action_setup, "coverage": action_coverage, "select": action_selection,
               "setup-docker": docker_setup, "docker-java": docker_java, "setup-java": action_java,
               "sonar-compile": sonar_compile}
    parser.add_argument("command", choices=choices)
    choices[parser.parse_args().command]()


if __name__ == "__main__":
    main()
