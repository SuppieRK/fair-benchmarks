"""Sample workload and Linux resources on the host that owns them."""

import hashlib
import json
import os
from contextlib import contextmanager
from pathlib import Path
from threading import Event, Lock, Thread
from time import monotonic_ns, time_ns

from harness.host_inventory import PROC, mount_inventory, system_memory, visible_cgroup
from harness.lifecycle import process_fields, process_resources
from harness.process_control import CHILD_SIGNALS, process_transition
from harness.process_policy import session_members

WINDOW_PHASES = ("warmup", "measurement")
WINDOW_BOUNDARIES = {f"{phase}-{edge}" for phase in WINDOW_PHASES for edge in ("start", "end")}

CPU_TICK_FIELDS = (
    "user",
    "nice",
    "system",
    "idle",
    "iowait",
    "irq",
    "softirq",
    "steal",
    "guest",
    "guest_nice",
)


def clock_anchor():
    before = monotonic_ns()
    wall = time_ns()
    return {"monotonic_ns": before, "utc_ns": wall, "monotonic_after_ns": monotonic_ns()}


@contextmanager
def phase(spans, name):
    record = {"start": clock_anchor()}
    spans[name] = record
    try:
        yield
    finally:
        record["end"] = clock_anchor()


def host_cpu_ticks():
    return {
        name: list(map(int, ticks))
        for line in (PROC / "stat").read_text().splitlines()
        for name, *ticks in (line.split(),)
        if name == "cpu" or (name.startswith("cpu") and name[3:].isdigit())
    }


def host_memory_bytes():
    fields = system_memory()
    return {
        field: int(fields[field].split()[0]) * 1024
        for field in ("MemAvailable", "SwapFree", "Dirty", "Writeback")
        if field in fields
    }


def key_values(path):
    return {
        key: int(value) for key, value in (line.split() for line in path.read_text().splitlines())
    }


def network_counter_group(path, group, selected):
    lines = path.read_text().splitlines()
    for header, counters in zip(lines[::2], lines[1::2]):
        protocol, *columns = header.split()
        contents, *values = counters.split()
        if protocol == contents == f"{group}:":
            return {
                name: int(count)
                for name, count in zip(columns, values, strict=True)
                if name in selected
            }
    raise ValueError(f"No {group} counters reported by procfs")


def interface_counters(proc=PROC):
    fields = {
        "received_bytes": 0,
        "received_errors": 2,
        "received_drops": 3,
        "transmitted_bytes": 8,
        "transmitted_errors": 10,
        "transmitted_drops": 11,
    }
    return {
        name.strip(): {key: int(values.split()[index]) for key, index in fields.items()}
        for name, _, values in (
            line.partition(":") for line in (proc / "net/dev").read_text().splitlines()[2:]
        )
    }


def workspace_storage(path):
    stat = path.stat()
    space = os.statvfs(path)
    device = (os.major(stat.st_dev), os.minor(stat.st_dev))
    counters = None
    for line in (PROC / "diskstats").read_text().splitlines():
        major, minor, name, *values = line.split()
        if (int(major), int(minor)) == device:
            counters = {"device": name, "linux_diskstats_fields": list(map(int, values))}
            break
    return {
        "available_bytes": space.f_bavail * space.f_frsize,
        "device": list(device),
        "counters": counters,
        "counters_unavailable": "Workspace device has no diskstats row"
        if counters is None
        else None,
    }


def public_resource_sample(record):
    def take(record, fields):
        return {key: record[key] for key in fields if key in record}

    fields = ("pid", "start_time_ticks", "cpu_seconds", "rss_kib", "peak_rss_kib")
    values = record.get("values", {})
    process = take(values.get("workload_process", {}), fields)
    return {
        **take(
            record,
            ("kind", "phase", "sample_finished_monotonic_ns", "clock_ticks_per_second"),
        ),
        "clock": take(record.get("clock", {}), ("monotonic_ns", "utc_ns")),
        "process": process,
        "resources": take(
            values,
            (
                "host_cpu_ticks",
                "allocated_cpu_ticks",
                "host_memory_bytes",
                "guest_oom_kill_count",
                "cgroup_memory.current",
                "cgroup_memory.peak",
                "workload_threads",
                "server_receive_queue",
                "tcp_counters",
                "tcp_extended_counters",
            ),
        ),
    }


def active_threads(pid):
    threads = []
    for task in (PROC / str(pid) / "task").iterdir():
        try:
            fields = (task / "stat").read_text().rsplit(")", 1)[1].split()
        except FileNotFoundError:
            continue
        ticks = int(fields[11]) + int(fields[12])
        if ticks:
            threads.append([int(task.name), int(fields[19]), ticks])
    return sorted(threads, key=lambda row: row[2], reverse=True)[:16]


def server_receive_queue(network, port):
    wanted = f"{port:04X}"
    queued = connected = 0
    for family in ("tcp", "tcp6"):
        try:
            with (network / family).open() as file:
                next(file, None)
                for line in file:
                    _, local, _, state, queues, *_ = line.split()
                    if state == "01" and local.rsplit(":", 1)[-1] == wanted:
                        connected += 1
                        queued += int(queues.split(":")[1], 16) > 0
        except FileNotFoundError:
            continue
    return [queued, connected]


class LinuxResources:
    """Collect cumulative counters in the launch context and one workload process."""

    def __init__(self, workspace):
        self.workspace = workspace
        self.serving_port = None
        try:
            self.mounts = mount_inventory()
        except OSError, ValueError:
            self.mounts = ()

    def cgroup(self, pid):
        member = PROC / (str(pid) if pid is not None else "self") / "cgroup"
        entries = [line.split(":", 2) for line in member.read_text().splitlines()]
        match, reason = visible_cgroup(entries, self.mounts)
        if not match:
            return (), reason
        mount, group = match
        ancestry = []
        for directory in (group, *group.parents):
            ancestry.append(directory)
            if directory == mount.point:
                break
        return ancestry, None

    def read_cgroup_samples(self, pid, read, values, unavailable):
        try:
            ancestry, reason = self.cgroup(pid)
        except (OSError, ValueError) as error:
            ancestry, reason = (), f"Cannot locate workload cgroup ({type(error).__name__})"
        if ancestry:
            values["cgroup_scope_ids"] = [
                hashlib.sha256(str(directory).encode()).hexdigest() for directory in ancestry
            ]
            leaf, *ancestors = ancestry
            for name in ("cpu.stat", "memory.events", "memory.stat"):
                read(f"cgroup_{name}", lambda name=name: key_values(leaf / name))
            for name in ("memory.current", "memory.peak"):
                read(f"cgroup_{name}", lambda name=name: int((leaf / name).read_text()))
            for name in ("io.stat", "cpu.pressure", "memory.pressure", "io.pressure"):
                read(f"cgroup_{name}", lambda name=name: (leaf / name).read_text().strip())
            for level, ancestor in enumerate(ancestors, 1):
                for name in ("cpu.stat", "memory.events"):
                    read(
                        f"ancestor_{level}_{name}",
                        lambda ancestor=ancestor, name=name: key_values(ancestor / name),
                    )
        else:
            unavailable["cgroup"] = reason

    @staticmethod
    def read_workload_samples(pid, start_time_ticks, read, values):
        def identified_process():
            if start_time_ticks is None:
                raise ProcessLookupError("Workload process identity could not be read")
            sample = process_resources(pid)
            if sample["start_time_ticks"] != start_time_ticks:
                raise ProcessLookupError("Workload process identity changed")
            return sample

        read("workload_process", identified_process)

        def observed_session():
            others = {}
            for member in session_members(pid):
                if member == pid:
                    continue
                key = f"session_member_{member}"
                read(key, lambda member=member: process_resources(member))
                if key in values:
                    others[member] = values.pop(key)
            samples = [values["workload_process"], *others.values()]
            return {
                "members": others,
                "live_cpu_seconds": sum(row["cpu_seconds"] for row in samples),
                "live_rss_kib_sum": sum(row["rss_kib"] for row in samples),
            }

        if "workload_process" in values:
            read("workload_session", observed_session)

    def snapshot(self, pid, start_time_ticks):
        unavailable = {"per_process_network": "Only namespace-wide network counters are sampled"}
        values = {}
        network = PROC / (str(pid) if pid is not None else "self") / "net"

        def read(name, collect):
            try:
                values[name] = collect()
            except (OSError, IndexError, KeyError, ValueError) as error:
                unavailable[name] = type(error).__name__

        read("host_cpu_ticks", host_cpu_ticks)
        read("host_memory_bytes", host_memory_bytes)
        read("guest_oom_kill_count", lambda: key_values(PROC / "vmstat")["oom_kill"])
        read("workspace_storage", lambda: workspace_storage(self.workspace))
        read(
            "tcp_counters",
            lambda: network_counter_group(
                network / "snmp",
                "Tcp",
                {"RetransSegs", "OutRsts", "EstabResets", "InSegs", "OutSegs"},
            ),
        )
        read(
            "tcp_extended_counters",
            lambda: network_counter_group(
                network / "netstat", "TcpExt", {"ListenOverflows", "ListenDrops", "TCPTimeouts"}
            ),
        )
        read("interface_counters", lambda: interface_counters(network.parent))
        read("network_namespace_id", lambda: (network.parent / "ns/net").stat().st_ino)
        for name in ("cpu", "memory", "io"):
            read(
                f"host_{name}_pressure",
                lambda name=name: (PROC / "pressure" / name).read_text().strip(),
            )
        self.read_cgroup_samples(pid, read, values, unavailable)
        if pid is not None:
            self.read_workload_samples(pid, start_time_ticks, read, values)
            if self.serving_port is not None:
                read("workload_threads", lambda: active_threads(pid))
                read(
                    "server_receive_queue", lambda: server_receive_queue(network, self.serving_port)
                )
        return {"values": values, "unavailable": unavailable}


class JournalCpuTicks:
    """Store allocated-core counters relative to the first sample, in CPU ID order."""

    def __init__(self, cpus):
        self.ids = tuple(sorted(cpus))
        self.base = None

    def encode(self, ticks):
        rows = [ticks[f"cpu{cpu}"] for cpu in self.ids]
        if not rows or any(len(row) < 8 for row in rows):
            raise ValueError("Missing allocated CPU counters")
        # Guest and guest_nice duplicate time already included in user and nice.
        columns = tuple(zip(*(row[:8] for row in rows), strict=True))
        if self.base is None:
            self.base = columns
            return {"ids": self.ids, "base": columns}
        return {
            "delta": [
                " ".join(str(now - start) for now, start in zip(column, base, strict=True))
                for column, base in zip(columns, self.base, strict=True)
            ]
        }


class ResourceTimeline:
    """Write periodic samples and phase changes to a recoverable local journal."""

    def __init__(self, path, *, interval=1, allocated_cpus=()):
        self.path = Path(path)
        self.interval = interval
        self.resources = LinuxResources(self.path.parent)
        self.cpu_ticks = JournalCpuTicks(allocated_cpus) if allocated_cpus else None
        self.stopped = Event()
        self.lock = Lock()
        self.phase = "baseline"
        self.pid = None
        self.start_time_ticks = None
        self.workload_exit = None
        self.sample_failure = None
        self.file = None

    def track_listener(self, port):
        self.resources.serving_port = port

    def _append(self, kind, details, *, sample=True):
        clock = clock_anchor()
        resources = self.resources.snapshot(self.pid, self.start_time_ticks) if sample else {}
        values = resources.get("values", {})
        captured_ns = monotonic_ns()
        journal = resources
        if self.cpu_ticks and "host_cpu_ticks" in values:
            compact = dict(values)
            ticks = compact.pop("host_cpu_ticks")
            if "cpu" in ticks:
                compact["host_cpu_ticks"] = {"cpu": ticks["cpu"]}
            try:
                compact["allocated_cpu_ticks"] = self.cpu_ticks.encode(ticks)
            except KeyError, ValueError:
                resources["unavailable"]["allocated_cpu_ticks"] = "Missing allocated CPU counters"
            journal = {**resources, "values": compact}
        self.file.write(
            json.dumps(
                {
                    "schema": 1,
                    "kind": kind,
                    "phase": self.phase,
                    "clock": clock,
                    "sample_finished_monotonic_ns": captured_ns,
                    "clock_ticks_per_second": os.sysconf("SC_CLK_TCK"),
                    "process_scope": "Live PIDs in the workload Linux session, RSS summed across PIDs",
                    "workload_pid": self.pid,
                    "cgroup_scope": "Sampled PID cgroup or harness baseline, potentially shared",
                    "cgroup_memory_peak_scope": "Cgroup high water mark can predate this run",
                    "network_scope": "Network namespace, including other processes",
                    "host_cpu_tick_fields": CPU_TICK_FIELDS,
                    "details": details,
                    **journal,
                },
                separators=(",", ":"),
            )
            + "\n"
        )
        self.file.flush()
        return resources.get("values", {})

    def mark(self, phase, *, pid=None, details=None, sample=True):
        with self.lock:
            self.phase = phase
            if phase in {"exit", "target-exit"}:
                self.workload_exit = details
            if pid != self.pid:
                self.pid = pid
                self.start_time_ticks = None
                if pid is not None:
                    try:
                        self.start_time_ticks = int(process_fields(pid)[19])
                    except OSError, IndexError, ValueError:
                        pass
            return self._append("phase", details or {}, sample=sample)

    def capture_boundary(self):
        with self.lock:
            self._append("boundary", {})

    def _sample(self):
        try:
            while not self.stopped.wait(self.interval):
                with self.lock:
                    self._append("sample", {})
        except Exception as error:
            self.sample_failure = {"type": type(error).__name__, "message": str(error)}
            self.stopped.set()

    @contextmanager
    def recording(self):
        with self.path.open("w", encoding="utf-8") as file:
            self.file = file
            self.mark("baseline")
            thread = None
            completed = False
            try:
                with process_transition(CHILD_SIGNALS):
                    thread = Thread(target=self._sample)
                    thread.start()
                yield self
                completed = True
            finally:
                with process_transition(CHILD_SIGNALS):
                    self.stopped.set()
                    if thread is not None and thread.ident is not None:
                        thread.join()
                    details = (
                        {"sampler_failure": self.sample_failure} if self.sample_failure else None
                    )
                    self.mark("shutdown", details=details, sample=not self.sample_failure)
                    self.file = None
            if completed and self.sample_failure:
                raise RuntimeError(
                    f"Resource sampler stopped early: {self.sample_failure['message']}"
                )
