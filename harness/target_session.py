"""Own target-side setup, checks, and resource samples for the timed runner."""

import os
import shutil
import sys
import sysconfig
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from time import monotonic_ns, time_ns

from harness.bundle_transfer import PUBLIC_BUILD_FIELDS, archive_path
from harness.corpus import CORPUS_FILE, catalog_fixture, file_corpus, read_rows
from harness.events import wire
from harness.host_inventory import check_cpu_cores, host_inventory
from harness.lifecycle import (
    Target,
    expect_health,
    prepare_fixtures,
    process_resources,
)
from harness.measure import open_upload_writers
from harness.peak_messages import signing_key
from harness.probes import complete_routes
from harness.resource_timeline import ResourceTimeline, clock_anchor
from harness.runtime import (
    Adapter,
    read_json,
    reuse_prepared_build,
    sha256_file,
    source_hashes,
    write_json,
)
from harness.target_isolation import PROFILE, isolated_workspace
from harness.verify import (
    SCENARIOS,
    check_suite_name,
    conformance,
    prepare_download_paths,
    run_checks,
    verification_target,
)


class LocalTargetSession:
    def __init__(self, adapter, workspace, cpus, *, load_cpus, bind_port=0, prepared=None):
        effective = cpus or tuple(sorted(os.sched_getaffinity(0)))
        context = workspace / "evidence/target"
        context.mkdir(parents=True)
        inventory = host_inventory(workspace, effective, role="target")
        self.limits = inventory["resource_limits"]
        self.allocated_cpus = inventory["cpu_ids"]
        write_json(context / "host.json", inventory)
        if load_cpus:
            check_cpu_cores((*effective, *load_cpus))
        fixtures = workspace / "fixtures"
        prepare_fixtures(fixtures)
        self.target = Target(
            prepared or adapter.prepare(workspace),
            context,
            fixtures,
            cpus=cpus,
            bind_port=bind_port,
        )
        source_hashes(adapter, context / "source.sha256")

    @contextmanager
    def running(self, scenario, *, seed):
        fixtures = self.target.fixtures
        if scenario == "catalog":
            (fixtures / "catalog.json").write_bytes(wire(catalog_fixture(seed)))
        if scenario == "download":
            file_corpus(
                self.target.context / "download", seed, 128, 128, 0, served=fixtures / "files"
            )
            self.target.download_paths = prepare_download_paths(fixtures)
            self.download_audit()
        if scenario == "webhook":
            (fixtures / "signing-key").write_bytes(signing_key(seed))
        path = self.target.context / "target-resources.ndjson"
        with ResourceTimeline(
            path, interval=0.25, allocated_cpus=self.allocated_cpus
        ).recording() as timeline:
            self.target.resource_timeline = timeline
            try:
                with self.target.running(startup_seed=seed):
                    timeline.track_listener(self.target.port)
                    conformance(self.target, scenario, measurement=scenario != "upload")
                    yield f"http://127.0.0.1:{self.target.port}"
                    complete_routes(self.target)
            finally:
                self.target.resource_timeline = None

    def full_conformance(self, suite_name):
        target = self.target
        preflight = verification_target(
            target.adapter,
            target.fixtures.parent / "check-fixtures",
            target.context.parent / "conformance",
        )
        with preflight.running():
            with (
                (preflight.context / "test.log").open("w") as log,
                redirect_stdout(log),
                redirect_stderr(log),
            ):
                status = run_checks(
                    ("startup", *SCENARIOS, "postflight"),
                    target=preflight,
                    report=True,
                    suite_name=suite_name,
                )
            if status:
                raise ValueError("Whole-server conformance failed. See conformance/test.log")

    def download_audit(self, suite_name=None):
        target = self.target
        audit = verification_target(
            target.adapter,
            target.fixtures.parent / "audit-fixtures",
            target.context.parent / "download-audit",
            audit=True,
        )
        if audit.trace:
            with audit.running():
                conformance(audit, "download", suite_name=suite_name)
        return bool(audit.trace)

    @contextmanager
    def running_cycle(self, request, build_directory):
        target = self.target
        seeds = request["seeds"]
        descriptor = request["prepared_build"]
        cycle = {
            "isolation": PROFILE if isolated_workspace() else None,
            **{
                key: request[key]
                for key in (
                    "contract_version",
                    "revision",
                    "run_id",
                    "language",
                    "adapter",
                    "launch",
                    "order",
                    "seeds",
                )
            },
            **{key: descriptor[key] for key in PUBLIC_BUILD_FIELDS},
            "phases": [],
        }

        @contextmanager
        def phase(name):
            span = {
                "name": name,
                "started_utc_ns": time_ns(),
                "started_monotonic_ns": monotonic_ns(),
            }
            cycle["phases"].append(span)
            try:
                yield span
                span.setdefault("status", "passed")
            except BaseException:
                span["status"] = "failed"
                raise
            finally:
                span["finished_monotonic_ns"] = monotonic_ns()
                span["finished_utc_ns"] = time_ns()
                write_json(target.context / "cycle.json", cycle)

        with phase("fixtures"):
            fixtures = target.fixtures
            (fixtures / "catalog.json").write_bytes(wire(catalog_fixture(seeds["catalog"])))
            (fixtures / "signing-key").write_bytes(signing_key(seeds["webhook"]))
            file_corpus(
                target.context / "download",
                seeds["download"],
                128,
                128,
                0,
                served=fixtures / "files",
            )

        if request["launch"] in (0, 1):
            # The upload durability check restarts its own server. Keep that startup and
            # its stored files outside the measured process's context.
            with phase("full-conformance"):
                self.full_conformance(check_suite_name(cycle, "full-conformance"))
            with phase("download-audit") as span:
                if not self.download_audit(check_suite_name(cycle, "download-audit")):
                    span["status"] = "unavailable"
            reuse_prepared_build(target.adapter.adapter, build_directory, descriptor)
        with ResourceTimeline(
            target.context / "target-resources.ndjson",
            interval=0.25,
            allocated_cpus=self.allocated_cpus,
        ).recording() as timeline:
            target.resource_timeline = timeline
            try:
                with ExitStack() as process:
                    with phase("startup"):
                        process.enter_context(target.running(startup_seed=seeds["json"]))
                        cycle["pid"] = target.pid
                        timeline.track_listener(target.port)
                    with phase("preflight"):
                        complete_routes(target, startup=True)
                    yield
                    with phase("postflight"):
                        complete_routes(target)
                    with phase("shutdown"):
                        process.close()
            finally:
                target.resource_timeline = None

    def ready(self):
        expect_health(self.target.request("GET", "/health"))

    def warm_download_cache(self):
        files = self.target.fixtures / "files"
        rows = read_rows(self.target.context / "download" / CORPUS_FILE)
        size = 0
        for name, length, _ in rows:
            data = (files / name).read_bytes()
            assert len(data) == int(length), f"Download fixture {name} has unexpected length"
            size += len(data)
        return {"files": len(rows), "bytes": size}

    def reset_uploads(self):
        files = list(self.target.uploads.iterdir())
        if any(path.is_symlink() or not path.is_file() for path in files):
            raise ValueError("Unexpected entry in upload storage before window")
        if files and open_upload_writers(self.target, files):
            raise ValueError("An upload writer is still open before window")
        for path in files:
            path.unlink()
        return {"files_removed": len(files)}

    def verify_uploads(self, receipts):
        saved = {}
        failures = {}
        staged = {
            (stat.st_dev, stat.st_ino)
            for path in self.target.spool.rglob("*")
            if path.is_file()
            for stat in (path.stat(),)
        }
        for name, size, digest in receipts:
            path = self.target.uploads / f"{name}.bin"
            try:
                if not path.is_file() or path.is_symlink() or path.stat().st_size != int(size):
                    failures[name] = f"Upload {name} has no complete stored file"
                    continue
                if sha256_file(path) != digest:
                    failures[name] = f"Stored upload {name} has incorrect bytes"
                    continue
                stat = path.stat()
                if (stat.st_dev, stat.st_ino) in staged:
                    failures[name] = f"Upload {name} still links to spool"
                    continue
            except FileNotFoundError:
                failures[name] = f"Stored upload {name} disappeared during verification"
            else:
                saved[path] = name
        still_open = open_upload_writers(self.target, saved) if saved else {}
        for path, error in still_open.items():
            failures[saved.pop(path)] = error
        for path in saved:
            path.unlink()
        return failures

    def sample(self, phase=None):
        process = self.target.process
        if process is None:
            raise ValueError("Adapter is stopped during resource sampling")
        if process.poll() is not None:
            raise ValueError(
                f"Adapter exited before resource sampling with code {process.returncode}"
            )
        pid = process.pid
        before = monotonic_ns()
        ticks = {}
        if phase and self.target.resource_timeline:
            ticks = self.target.resource_timeline.mark(phase, pid=pid).get("host_cpu_ticks", {})
        try:
            resources = process_resources(pid)
            cpus = sorted(os.sched_getaffinity(pid))
        except OSError:
            process.poll()
            raise
        return {
            **resources,
            "cpus": cpus,
            "allocated_cpus": self.allocated_cpus,
            "host_cpu_ticks": {
                f"cpu{i}": ticks[f"cpu{i}"] for i in self.allocated_cpus if f"cpu{i}" in ticks
            },
            "cpu_capacity": self.limits["cpu_capacity"],
            "resource_read_started_ns": before,
            **clock_anchor(),
        }


@contextmanager
def external_session(request, workspace):
    adapter = Adapter(request["language"], request["adapter"])
    descriptor = request["prepared_build"]
    base = Path(request["workspace_dir"]) / descriptor["build_id"]
    directory = base / adapter.language / adapter.name
    if read_json(directory / "bundle-transfer.json") != {
        "bytes": descriptor["bundle_bytes"],
        "sha256": descriptor["bundle_sha256"],
    }:
        raise ValueError("The installed target bundle identity has changed")
    prepared = reuse_prepared_build(adapter, directory, descriptor)
    if adapter.language == "java":
        from harness.jdk import verify_installed_java

        release_path = archive_path(base, "release")
        installed = read_json(directory / "evidence/runtime-jdk.json")
        if sha256_file(release_path) != installed["release_sha256"]:
            raise ValueError("The JDK release differs from sealed install evidence")
        verify_installed_java(base / "jdk", archive_path(base, "jdk"), read_json(release_path))
    shutil.copytree(directory / "evidence", workspace / "evidence", dirs_exist_ok=True)
    session = LocalTargetSession(
        adapter,
        workspace,
        (),
        load_cpus=(),
        bind_port=request["backend_port"],
        prepared=prepared,
    )
    # pytest runs in-process so it can restart the real target for upload durability.
    venv = base / "conformance" / "venv"
    packages = sysconfig.get_path(
        "purelib", scheme="venv", vars={"base": str(venv), "platbase": str(venv)}
    )
    if not all(
        (Path(packages) / name / "__init__.py").is_file() for name in ("pytest", "pytest_bdd")
    ):
        raise ValueError("Missing installed conformance packages for this target lease")
    sys.path.insert(0, packages)
    try:
        running = (
            session.running_cycle(request, directory)
            if request["scenario"] == "cycle"
            else session.running(request["scenario"], seed=request["seed"])
        )
        with running:
            yield session
    finally:
        sys.path.remove(packages)
        reuse_prepared_build(adapter, directory, descriptor)
