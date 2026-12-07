"""Verify the workload's dedicated file-read probes when strace is available."""

import os
import re
import shutil
import subprocess
import time

READ = re.compile(r" (read|readv|pread64|preadv|preadv2|sendfile|splice|copy_file_range)\(")
RETURN = re.compile(r" = (\d+)(?:\s|$)")
TRACE_FILE = "file-access.strace"


def download_trace(context, paths, *, required=False):
    requested = os.environ.get("PILOT_DOWNLOAD_TRACE", "strace")
    tool = shutil.which(requested)
    if tool is None:
        if required or "PILOT_DOWNLOAD_TRACE" in os.environ:
            raise ValueError(f"Could not find requested strace binary: {requested}")
        return ()
    probe = subprocess.run(
        [tool, "--seccomp-bpf", "-f", "-qq", "-e", "trace=none", "-o", os.devnull, "/bin/true"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if probe.returncode:
        raise ValueError(f"Cannot trace the download audit with {tool}: {probe.stderr.strip()}")
    command = [
        tool,
        "--seccomp-bpf",
        "-DDD",
        "-f",
        "-yy",
        "-qq",
        "-ttt",
        "-s",
        "0",
        "-e",
        "signal=none",
        "-e",
        "trace=open,openat,openat2,read,readv,pread64,preadv,preadv2,sendfile,splice,copy_file_range,mmap",
        "-o",
        str(context / TRACE_FILE),
    ]
    for path in paths:
        command.extend(("-P", str(path)))
    return command


def trace_position(context):
    log = context / TRACE_FILE
    return len(log.read_text().splitlines()) if log.exists() else None


def bytes_read(lines, path):
    pending = set()
    count = 0
    for line in lines:
        thread, _, _ = line.partition(" ")
        if f"<{path}>" in line and READ.search(line):
            if line.endswith("<unfinished ...>"):
                pending.add(thread)
                continue
        elif thread in pending and " resumed>" in line:
            pending.remove(thread)
        else:
            continue
        if result := RETURN.search(line):
            count += int(result[1])
    return count


def expect_file_reads(context, path, first_line, expected):
    trace = context / TRACE_FILE
    deadline = time.monotonic() + 0.25
    while True:
        lines = trace.read_text().splitlines()[first_line:]
        actual = bytes_read(lines, path)
        if actual >= expected:
            break
        assert time.monotonic() < deadline, (
            f"Expected a {expected}-byte file read from {path}, observed {actual}"
        )
        time.sleep(0.01)
    with (context / "file-reads.tsv").open("a", encoding="utf-8") as file:
        file.write(f"{path.name}\t{first_line}\t{actual}\n")
