"""Build the message driver and retain benchmark evidence."""

import os
import subprocess
import tarfile
from math import ceil
from pathlib import Path

from harness.jdk import check_java_version
from harness.runtime import JAVA_VERSION, ROOT, logged_run, sha256_file, write_hash_manifest

ZRK_VERSION = "3.0.5"
ZRK_REPORT = "zrk.json"
ZRK_LOG = "zrk.log"


def open_upload_writers(target, saved):
    identities = {(stat.st_dev, stat.st_ino): path for path in saved for stat in (path.stat(),)}
    proc = Path(f"/proc/{target.pid}")
    open_writers = {}
    for descriptor in (proc / "fd").iterdir():
        try:
            stat = descriptor.stat()
            path = identities.get((stat.st_dev, stat.st_ino))
            if path is not None:
                flags = next(
                    line.split()[1]
                    for line in (proc / "fdinfo" / descriptor.name).read_text().splitlines()
                    if line.startswith("flags:")
                )
                if int(flags, 8) & os.O_ACCMODE != os.O_RDONLY:
                    open_writers[path] = f"Upload writer still open: fd {descriptor.name}"
        except FileNotFoundError:
            continue
    return open_writers


def latency(values):
    ordered = sorted(values)
    count = len(ordered)
    return {
        "min": ordered[0],
        "max": ordered[-1],
        "mean": sum(ordered) / count,
        **{f"p{p}": ordered[ceil(count * p / 100) - 1] for p in (50, 90, 95, 99)},
    }


def generator_java(environment):
    java_home = environment.get("PILOT_JAVA_HOME") or environment.get("JAVA_HOME")
    if not java_home:
        raise ValueError(f"Set JAVA_HOME to Linux Temurin {JAVA_VERSION}")
    java = Path(java_home) / "bin/java"
    found = subprocess.check_output([java, "-version"], stderr=subprocess.STDOUT, text=True)
    check_java_version(found)
    return java, found


def build_gatling(environment, workspace, window):
    build = workspace / "build"
    java, found = generator_java(environment)
    (window / "gatling-java-version.txt").write_text(found)
    runner = build / "gatling"
    classpath = build / "gatling-classpath"
    maven_env = {**environment, "JAVA_HOME": str(java.parent.parent)}
    logged_run(
        [
            "mvn",
            "-B",
            "-ntp",
            "-f",
            ROOT / "harness/gatling/pom.xml",
            f"-Dbench.build.directory={runner}",
            f"-Dmdep.outputFile={classpath}",
            "compile",
            "dependency:build-classpath",
        ],
        window / "gatling-build.log",
        env=maven_env,
    )
    jars = classpath.read_text().strip().split(os.pathsep)
    (window / "gatling-runtime-artifacts.txt").write_text(
        "".join(f"{sha256_file(Path(jar))}  {jar}\n" for jar in jars)
    )
    classes = runner / "classes"
    write_hash_manifest(
        window / "gatling-build.sha256",
        runner,
        (file for file in classes.rglob("*") if file.is_file()),
    )
    return gatling_prefix(java, (classes, *jars))


def gatling_prefix(java, classpath):
    return (
        str(java),
        "--add-opens=java.base/java.lang=ALL-UNNAMED",
        "--enable-native-access=ALL-UNNAMED",
        "-cp",
        os.pathsep.join(map(str, classpath)),
    )


def websocket_endpoint(http_origin):
    # The benchmark contract specifies plaintext HTTP/1.1 upgrade and synthetic data.
    return http_origin.replace("http://", "ws://", 1)  # NOSONAR(S5332)


def webhook_command(prefix, endpoint, path, *, seconds, concurrency, connection_spread):
    return [
        *prefix,
        f"-Dbench.webhooks.directory={path}",
        f"-Dbench.webhooks.target={endpoint}",
        f"-Dbench.webhooks.seconds={seconds}",
        f"-Dbench.webhooks.concurrency={concurrency}",
        f"-Dbench.webhooks.connectionSpread={connection_spread}",
        "io.gatling.app.Gatling",
        "-s",
        "bench.runner.WebhookSimulation",
        "-rf",
        path / "gatling",
        "-nr",
    ]


def bundle(workspace, evidence, *, compresslevel=9):
    (evidence / "SHA256SUMS").write_text(
        "".join(
            f"{sha256_file(path)}  ./{path.relative_to(evidence).as_posix()}\n"
            for path in sorted(evidence.rglob("*"))
            if path.is_file() and path.name != "SHA256SUMS"
        )
    )
    archive = workspace / "evidence.tar.gz"
    with tarfile.open(archive, "w:gz", compresslevel=compresslevel) as packed:
        packed.add(evidence, arcname="evidence")
    (workspace / "evidence.tar.gz.sha256").write_text(f"{sha256_file(archive)}  {archive.name}\n")
    return archive
