"""Inspect live Linux adapter state against the shared run profile."""

import hashlib
import os
import re
import stat
import sys
import sysconfig
from pathlib import Path

SYSTEM_LIBRARIES = re.compile(
    r"(?:ld-linux-[a-z0-9_-]+|lib(?:c|m|dl|pthread|rt|gcc_s|stdc\+\+|z|zstd|bz2|lzma|ffi|"
    r"crypto|ssl|expat|resolv|sqlite3|nss_[a-z]+|util|uuid))(?:\.so(?:\.\d+)*)"
)


SYSTEM_LIBRARY_ROOTS = frozenset(
    Path(root).resolve() for root in ("/lib", "/lib64", "/usr/lib", "/usr/lib64")
)


def allowed_system_library(library):
    return bool(SYSTEM_LIBRARIES.fullmatch(library.name)) and any(
        library.is_relative_to(root) for root in SYSTEM_LIBRARY_ROOTS
    )


def scheduling(thread):
    return (
        os.sched_getscheduler(thread),
        os.sched_getaffinity(thread),
        os.getpriority(os.PRIO_PROCESS, thread),
    )


def session_members(session):
    for entry in Path("/proc").iterdir():
        if entry.name.isdecimal():
            try:
                pid = int(entry.name)
                if os.getsid(pid) == session:
                    yield pid
            except ProcessLookupError:
                continue


def check_session(pid):
    others = [str(member) for member in session_members(pid) if member != pid]
    if others:
        raise ValueError(f"Adapter session {pid} contains other processes: {', '.join(others)}")


def check_threads(process, cpus):
    scheduler, affinity, nice = scheduling(0)
    expected = scheduler, cpus or affinity, nice
    for task in (process / "task").iterdir():
        try:
            settings = scheduling(int(task.name))
        except FileNotFoundError, ProcessLookupError:
            continue
        if settings != expected:
            raise ValueError(f"Adapter thread {task.name} changed its CPU scheduling or affinity")


def native_mappings(process):
    for line in (process / "maps").read_text().splitlines():
        fields = line.split(maxsplit=5)
        if len(fields) == 6 and "x" in fields[1] and fields[5].startswith("/"):
            path = fields[5]
            if path.endswith(" (deleted)"):
                raise ValueError(f"Adapter mapped a deleted executable file: {path}")
            yield Path(path).resolve()


def check_native_mappings(process, target):
    command = Path(target.adapter.command[0])
    executable = command.resolve()
    runtime = [executable.parent.parent / "lib"]
    approved_files = {executable}
    if target.adapter.adapter.language == "python":
        runtime = [Path(sys.base_prefix) / "lib", command.parent.parent / "lib"]
        if target.coverage and (tools := target.adapter.environment.get("PILOT_PYTHON_COVERAGE")):
            extension = sysconfig.get_config_var("EXT_SUFFIX")
            approved_files.add((Path(tools) / "coverage" / f"tracer{extension}").resolve())
    unexpected = set()
    for library in native_mappings(process):
        if library in approved_files or any(library.is_relative_to(path) for path in runtime):
            continue
        if allowed_system_library(library):
            continue
        unexpected.add(str(library))
    if unexpected:
        raise ValueError(f"Adapter mapped unexpected native code: {', '.join(sorted(unexpected))}")


def writable_file(process, fd):
    try:
        if not stat.S_ISREG(fd.stat().st_mode):
            return None
        info = (process / "fdinfo" / fd.name).read_text()
        path = Path(os.readlink(fd))
    except FileNotFoundError:
        return None
    flags = re.search(r"^flags:\s+([0-7]+)$", info, re.MULTILINE)
    if flags is None:
        raise ValueError(f"Unable to read flags for adapter descriptor {fd.name}")
    return path.resolve() if int(flags[1], 8) & os.O_ACCMODE else None


def check_writers(process, writable):
    for fd in (process / "fd").iterdir():
        if int(fd.name) > 2 and (path := writable_file(process, fd)) is not None:
            if not any(path.is_relative_to(directory) for directory in writable):
                raise ValueError(
                    f"Adapter holds a writable file outside its run directories: {path}"
                )


def check_process(target):
    process = Path(f"/proc/{target.pid}")
    if target.process.poll() is not None:
        raise ValueError(f"Adapter stopped early with exit code {target.process.returncode}")
    check_session(target.pid)
    check_threads(process, target.cpus)
    check_native_mappings(process, target)
    check_writers(process, (target.home, target.spool, target.uploads))


def fixture_entry(path):
    mode = path.lstat().st_mode
    if stat.S_ISREG(mode):
        with path.open("rb") as file:
            return mode, hashlib.file_digest(file, "sha256").hexdigest()
    if stat.S_ISLNK(mode):
        return mode, os.readlink(path)
    return mode, None


def snapshot_fixtures(root):
    return {path.relative_to(root): fixture_entry(path) for path in (root, *root.rglob("*"))}


def check_stopped_files(home, fixtures, initial):
    if not home.is_dir() or home.is_symlink() or next(home.iterdir(), None) is not None:
        raise ValueError(f"Adapter HOME must remain an empty directory: {home}")
    actual = snapshot_fixtures(fixtures) if fixtures.exists() else {}
    if actual != initial:
        changed = sorted(
            str(path)
            for path in initial.keys() | actual.keys()
            if actual.get(path) != initial.get(path)
        )
        raise ValueError(f"Adapter modified read-only fixtures: {', '.join(changed[:10])}")
