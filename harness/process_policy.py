"""Inspect live Linux adapter state against the shared run profile."""

import os
import re
import stat
import sys
import sysconfig
from pathlib import Path

SYSTEM_LIBRARIES = re.compile(
    r"(?:ld-linux-[a-z0-9_-]+|lib(?:c|m|dl|pthread|rt|gcc_s|stdc\+\+|z|zstd|bz2|lzma|ffi|"
    r"crypto|ssl|expat|resolv|sqlite3|nss_[a-z]+|uuid))(?:\.so(?:\.\d+)*)"
)


def scheduling(thread):
    return (
        os.sched_getscheduler(thread),
        os.sched_getaffinity(thread),
        os.getpriority(os.PRIO_PROCESS, thread),
    )


def check_threads(pid, process):
    expected = scheduling(0)
    for task in (process / "task").iterdir():
        try:
            children = (task / "children").read_text().split()
            settings = scheduling(int(task.name))
        except FileNotFoundError, ProcessLookupError:
            continue
        if children:
            raise ValueError(f"Adapter {pid} started child processes: {', '.join(children)}")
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
        if library.is_relative_to(Path("/usr/lib")) and SYSTEM_LIBRARIES.fullmatch(library.name):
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
    check_threads(target.pid, process)
    check_native_mappings(process, target)
    check_writers(process, (target.home, target.spool, target.uploads, target.fixtures))
