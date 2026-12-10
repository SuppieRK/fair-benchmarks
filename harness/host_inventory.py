"""Record Linux host information and the constraints visible to the benchmark."""

import hashlib
import os
import platform
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from time import monotonic_ns, time_ns

PROC = Path("/proc")
SYS = Path("/sys")
MACHINE_FIELDS = ("allocation", "plan", "provider", "zone")
CPU_MAX = "cpu.max"
MEMORY_MAX = "memory.max"
CGROUP_LIMIT_FILES = (CPU_MAX, MEMORY_MAX, "memory.high", "memory.swap.max")


def boot_digest():
    boot = optional_text(PROC / "sys/kernel/random/boot_id")
    return hashlib.sha256(boot.encode()).hexdigest() if boot else None


def target_environment():
    rows = subprocess.check_output(
        ["dpkg-query", "-W", "-f", r"${db:Status-Status} ${Package} ${Architecture} ${Version}\n"],
        env={**os.environ, "LC_ALL": "C"},
    )
    installed = sorted(row for row in rows.splitlines() if row.startswith(b"installed "))
    if not installed:
        raise ValueError("Missing installed target package inventory")
    digest = hashlib.sha256(b"\n".join(installed) + b"\n").hexdigest()
    return {"kernel": platform.release(), "packages_sha256": digest}


@dataclass(frozen=True)
class Mount:
    root: PurePosixPath
    point: Path
    filesystem: str
    device: str


def mount_inventory(proc=PROC):
    def unescape(value):
        return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), value)

    mounts = []
    for line in (proc / "self/mountinfo").read_text().splitlines():
        fixed, filesystem = line.split(" - ", 1)
        _, _, device, root, point, *_ = fixed.split()
        mounts.append(
            Mount(
                PurePosixPath(unescape(root)), Path(unescape(point)), filesystem.split()[0], device
            )
        )
    return mounts


def system_memory(proc=PROC):
    return {
        key: value
        for line in (proc / "meminfo").read_text().splitlines()
        for key, _, value in (line.partition(":"),)
    }


def cpu_topology(cpus):
    topology = SYS / "devices/system/cpu"
    if not set(cpus) <= os.sched_getaffinity(0):
        raise ValueError("Select CPU IDs available to this Linux process")
    return {
        cpu: {
            key: int((topology / f"cpu{cpu}/topology" / key).read_text())
            for key in ("physical_package_id", "core_id")
        }
        for cpu in cpus
    }


def scoped_siblings(cpu, name, cpus):
    text = optional_text(SYS / f"devices/system/cpu/cpu{cpu}/topology/{name}_cpus_list")
    if text is None:
        return None
    ids = set()
    for entry in text.split(","):
        first, _, last = entry.partition("-")
        ids.update(range(int(first), int(last or first) + 1))
    return sorted(ids.intersection(cpus))


def sibling_groups(cpus, observe):
    groups = []
    indices = {}
    siblings = {}
    for cpu in cpus:
        siblings[cpu] = {}
        for level in ("core", "package"):
            members = observe(cpu, level)
            index = None
            if members is not None:
                key = tuple(members)
                index = indices.setdefault(key, len(groups))
                if index == len(groups):
                    groups.append(members)
            siblings[cpu][level] = index
    return siblings, groups


def workload_inventory(host, workload):
    if "allocations" not in host:
        return host.get("by_workload", {}).get(workload, {})
    key = host["allocations"][workload]
    if key == "health":
        return {k: v for k, v in host.items() if k not in {"allocations", "other_allocations"}}
    return host["other_allocations"][key]


def allocated_inventories(profiles, collect):
    names = {}
    inventories = {}
    allocations = {}
    for workload in ("health", *(name for name in profiles if name != "health")):
        cpus = tuple(sorted(profiles[workload]["load_cpus"]))
        if cpus not in names:
            names[cpus] = workload
            inventories[workload] = collect(list(cpus))
        allocations[workload] = names[cpus]
    return {
        **inventories.pop("health"),
        "allocations": allocations,
        "other_allocations": inventories,
    }


def check_cpu_cores(cpus):
    cores = cpu_topology(cpus)
    locations = {tuple(core.values()) for core in cores.values()}
    if len(locations) != len(cpus):
        raise ValueError("Select separate CPU IDs on distinct guest cores")
    return cores


def select_guest_cpus(count=None):
    if count is not None and (type(count) is not int or count < 1):
        raise ValueError("The number of guest cores must be a positive integer")
    topology = cpu_topology(sorted(os.sched_getaffinity(0)))
    per_core = {}
    boot_core = topology.get(0)
    for cpu in sorted(topology, key=lambda cpu: (topology[cpu] == boot_core, cpu == 0, cpu)):
        per_core.setdefault(tuple(topology[cpu].values()), cpu)
    if count is not None and len(per_core) < count:
        raise ValueError(
            f"The runner exposes only {len(per_core)} distinct guest cores; {count} required"
        )
    return list(per_core.values())[:count]


def optional_text(path):
    try:
        return path.read_text().strip()
    except FileNotFoundError:
        return None


def visible_cgroup(entries, mounts):
    membership = next(
        (path for hierarchy, controller, path in entries if hierarchy == "0" and not controller),
        None,
    )
    if not membership:
        return None, "No cgroup v2 membership"
    member = PurePosixPath(membership)
    if not member.is_absolute() or ".." in member.parts:
        return None, "The cgroup v2 membership is outside the visible mounts"
    candidates = []
    for mount in mounts:
        if mount.filesystem == "cgroup2" and member.is_relative_to(mount.root):
            group = mount.point / member.relative_to(mount.root)
            if group.is_dir() and (mount.point / "cgroup.controllers").is_file():
                candidates.append((mount, group))
    if not candidates:
        return None, "The cgroup v2 membership is outside the visible mounts"
    return min(candidates, key=lambda match: len(match[0].root.parts)), None


def cgroup_limit(name, value, level):
    if name == CPU_MAX:
        quota, period = value.split()
        quota_us = None if quota == "max" else int(quota)
        period_us = int(period)
        if period_us <= 0 or (quota_us is not None and quota_us <= 0):
            raise ValueError("Invalid cgroup CPU ceiling")
        return {"level": level, "quota_us": quota_us, "period_us": period_us}
    limit = None if value == "max" else int(value)
    if limit is not None and limit < 0:
        raise ValueError("Invalid cgroup memory ceiling")
    return {"level": level, "bytes": limit}


def memory_limits(proc):
    memory_unavailable = {}
    memory_read_failure = None
    try:
        memory = system_memory(proc)
    except OSError as error:
        memory = {}
        memory_read_failure = f"Cannot read /proc/meminfo ({type(error).__name__})"
    memory_bytes = {}
    for field, name in (
        ("MemTotal", "machine_memory_bytes"),
        ("MemAvailable", "machine_memory_available_bytes"),
        ("SwapTotal", "machine_swap_bytes"),
    ):
        try:
            memory_bytes[name] = int(memory[field].split()[0]) * 1024
        except KeyError, IndexError, ValueError:
            memory_bytes[name] = None
            missing_field = f"No usable {field} value in /proc/meminfo"
            memory_unavailable[name] = memory_read_failure or missing_field
    return memory_bytes, memory_unavailable


def cgroup_membership(proc, mounts):
    legacy = set()
    try:
        entries = [line.split(":", 2) for line in (proc / "self/cgroup").read_text().splitlines()]
        legacy = {"cpu", "memory"}.intersection(
            name for _, controllers, _ in entries for name in controllers.split(",")
        )
        match, visibility = visible_cgroup(
            entries, mounts if mounts is not None else mount_inventory(proc)
        )
    except (OSError, ValueError) as error:
        return None, legacy, f"Cgroup membership inspection failed ({type(error).__name__})"
    return match, legacy, visibility


def read_cgroup_limits(group, mount_point, controls, control_text, missing):
    for level, directory in enumerate((group, *group.parents)):
        for name in controls:
            value = control_text(directory, name)
            if value:
                try:
                    controls[name].append(cgroup_limit(name, value, level))
                except ValueError:
                    missing[name] = "Cgroup setting did not contain a valid limit"
        if directory == mount_point:
            break


def cgroup_limits(proc, mounts):
    controls = {name: [] for name in CGROUP_LIMIT_FILES}
    placement = {"cpuset.cpus.effective": None, "cpuset.mems.effective": None}
    missing = {}

    def control_text(directory, name):
        try:
            return optional_text(directory / name)
        except OSError as error:
            missing[name] = f"Cannot read cgroup setting ({type(error).__name__})"
            return None

    match, legacy, visibility = cgroup_membership(proc, mounts)
    if match:
        mount, group = match
        for name in placement:
            placement[name] = control_text(group, name)
        mount_type = control_text(mount.point, "cgroup.type")
        if mount.root != PurePosixPath("/") or mount_type is not None or "cgroup.type" in missing:
            visibility = "Cgroup ancestry above the mounted subtree is unavailable"
        read_cgroup_limits(group, mount.point, controls, control_text, missing)
    for controller in sorted(legacy):
        missing[f"{controller}.max"] = "Limit is managed by a legacy cgroup controller"
    return controls, placement, missing, visibility


def resource_limits(cpus, *, proc=PROC, mounts=None):
    memory_bytes, memory_unavailable = memory_limits(proc)
    machine_memory = memory_bytes["machine_memory_bytes"]
    controls, placement, missing, visibility = cgroup_limits(proc, mounts)
    observed_cpu = min(
        (
            item["quota_us"] / item["period_us"]
            for item in controls[CPU_MAX]
            if item["quota_us"] is not None
        ),
        default=None,
    )
    observed_ram = min(
        (item["bytes"] for item in controls[MEMORY_MAX] if item["bytes"] is not None),
        default=None,
    )
    cpu_ceiling = len(cpus) if observed_cpu is None else min(len(cpus), observed_cpu)
    ram_ceiling = machine_memory
    if machine_memory is not None and observed_ram is not None:
        ram_ceiling = min(machine_memory, observed_ram)
    cpu_visible = visibility is None and CPU_MAX not in missing
    ram_visible = visibility is None and MEMORY_MAX not in missing
    for name, value in {**placement, **controls}.items():
        if not value:
            missing.setdefault(name, visibility or "Controller setting is absent or disabled")
    return {
        "cpu_capacity": cpu_ceiling if cpu_visible else None,
        "memory_limit_bytes": ram_ceiling if ram_visible else None,
        **memory_bytes,
        "memory_unavailable": memory_unavailable,
        "visible_cgroup_cpu_quota_cpus": observed_cpu,
        "visible_cgroup_memory_limit_bytes": observed_ram,
        "cgroup_effective_cpu_list": placement["cpuset.cpus.effective"],
        "cgroup_effective_memory_node_list": placement["cpuset.mems.effective"],
        "cgroup_limits_visible": cpu_visible and ram_visible,
        "cgroup_visibility_reason": visibility,
        "visible_cgroup_controller_settings": controls,
        "cgroup_unavailable": missing,
    }


def cpu_models(proc, cpus):
    identities = {}
    keys = (
        "vendor_id",
        "model name",
        "CPU implementer",
        "CPU architecture",
        "CPU variant",
        "CPU part",
        "CPU revision",
    )
    for record in (proc / "cpuinfo").read_text().split("\n\n"):
        fields = {}
        for line in record.splitlines():
            name, _, value = line.partition(":")
            fields[name.strip()] = value.strip()
        processor = fields.get("processor")
        if processor and processor.isdigit() and int(processor) in cpus:
            model = {key: fields[key] for key in keys if key in fields}
            if model:
                identities[int(processor)] = model
    return identities or None


def workspace_filesystem(workspace, mounts):
    path = workspace.resolve()
    space = os.statvfs(path)
    device_id = path.stat().st_dev
    device = f"{os.major(device_id)}:{os.minor(device_id)}"
    sources = [
        mount for mount in mounts if mount.device == device and path.is_relative_to(mount.point)
    ]
    mount = max(sources, key=lambda item: len(item.point.parts), default=None)
    return {
        "type": mount.filesystem if mount else None,
        "capacity_bytes": space.f_blocks * space.f_frsize,
        "available_bytes": space.f_bavail * space.f_frsize,
    }


def network_interfaces(observe):
    interfaces = {}
    for entry in sorted((SYS / "class/net").iterdir()):
        interface_type = observe(
            f"interfaces.{entry.name}.type", lambda entry=entry: optional_text(entry / "type")
        )
        interfaces[entry.name] = {
            "operstate": observe(
                f"interfaces.{entry.name}.operstate",
                lambda entry=entry: optional_text(entry / "operstate"),
            ),
            "mtu": observe(
                f"interfaces.{entry.name}.mtu", lambda entry=entry: optional_text(entry / "mtu")
            ),
            "loopback": interface_type == "772" if interface_type is not None else None,
        }
    return interfaces


def runner_identity(environment):
    if environment.get("GITHUB_ACTIONS") != "true":
        return None
    fields = {
        "os": "RUNNER_OS",
        "architecture": "RUNNER_ARCH",
        "environment": "BENCHMARK_RUNNER_ENVIRONMENT",
        "label": "BENCHMARK_RUNNER_LABEL",
        "image_os": "ImageOS",
        "image_version": "ImageVersion",
        "repository": "GITHUB_REPOSITORY",
        "run_id": "GITHUB_RUN_ID",
        "run_attempt": "GITHUB_RUN_ATTEMPT",
        "job": "GITHUB_JOB",
        "scenario": "BENCHMARK_SCENARIO",
    }
    identity = {name: environment.get(variable) for name, variable in fields.items()}
    identity["environment"] = identity["environment"] or environment.get("RUNNER_ENVIRONMENT")
    return identity


def machine_labels(values):
    if values is not None and (
        not isinstance(values, dict)
        or not values.keys() <= set(MACHINE_FIELDS)
        or any(
            not isinstance(text, str)
            or not text.strip()
            or len(text) > 128
            or not text.isprintable()
            for text in values.values()
        )
    ):
        raise ValueError("Set machine metadata using provider, plan, zone, or allocation labels")
    return {name: (values or {}).get(name) for name in MACHINE_FIELDS}


def workload_protocol(scenario):
    if scenario == "cycle":
        return "HTTP/1.1 and WebSocket via HTTP/1.1 upgrade"
    return "WebSocket via HTTP/1.1 upgrade" if scenario == "websocket" else "HTTP/1.1"


def external_deployment(scenario, machine, traffic_path):
    declared = machine_labels(machine)
    if traffic_path is not None and (not isinstance(traffic_path, str) or not traffic_path.strip()):
        raise ValueError("Identify the qualified forwarding configuration in traffic_path")
    unavailable = {
        f"declared_machine.{name}": "Field was not configured in the target profile"
        for name, value in declared.items()
        if value is None
    }
    if traffic_path is None:
        unavailable["traffic_path"] = "Forwarding configuration was not supplied"
    return {
        "declared_machine": declared,
        "target_allocation": "inherited-whole-machine",
        "control_transport": "OpenSSH",
        "traffic_path": traffic_path,
        "traffic_protocol": workload_protocol(scenario),
        "unavailable_deployment_fields": unavailable,
    }


def reported_os(observe, unavailable):
    os_release = observe("os", platform.freedesktop_os_release) or {}
    os_fields = {key: os_release.get(key) for key in ("ID", "VERSION_ID", "PRETTY_NAME")}
    for name, value in os_fields.items():
        if value is None:
            unavailable[f"os.{name}"] = "Field was not provided by os-release"
    return os_fields


def reported_runner(role, environment, unavailable):
    environment = os.environ if environment is None else environment
    runner = runner_identity(environment) if role == "generator" else None
    if runner:
        for name, value in runner.items():
            if value is None:
                unavailable[f"github_actions.{name}"] = "Field was not exposed to the job"
    return runner


def host_inventory(workspace, cpus, *, role, environment=None):
    info = os.uname()
    affinity = sorted(os.sched_getaffinity(0))
    unavailable = {}

    def observe(name, read):
        try:
            value = read()
        except OSError as error:
            unavailable[name] = f"Linux interface could not be read ({type(error).__name__})"
            return None
        if value is None:
            unavailable[name] = "Field was not exposed by the Linux interface"
        return value

    mounts = observe("mount_inventory", mount_inventory) or []
    clock_start = monotonic_ns()
    wall = time_ns()
    clock_end = monotonic_ns()
    os_fields = reported_os(observe, unavailable)
    models = observe("cpu_models", lambda: cpu_models(PROC, set(cpus)))
    filesystem = observe("workspace_filesystem", lambda: workspace_filesystem(workspace, mounts))
    if filesystem and filesystem["type"] is None:
        unavailable["workspace_filesystem.type"] = "No matching mount visible for the workspace"
    boot = observe("boot_id_sha256", boot_digest)
    online_cpus = observe(
        "online_cpu_list", lambda: optional_text(SYS / "devices/system/cpu/online")
    )
    cores = observe("guest_cores", lambda: cpu_topology(cpus))

    def read_siblings(cpu, name):
        return observe(f"cpu_siblings.{cpu}.{name}", lambda: scoped_siblings(cpu, name, cpus))

    siblings, groups = sibling_groups(cpus, read_siblings)
    interfaces = observe("interfaces", lambda: network_interfaces(observe))
    runner = reported_runner(role, environment, unavailable)
    return {
        "schema": 2,
        "role": role,
        "location": "wsl2" if "microsoft" in info.release.lower() else "linux",
        "kernel": info.release,
        "architecture": info.machine,
        "os": os_fields,
        "harness_python": platform.python_version(),
        "boot_id_sha256": boot,
        "clock_anchor": {
            "monotonic_before_ns": clock_start,
            "utc_ns": wall,
            "monotonic_after_ns": clock_end,
        },
        "cpu_ids": sorted(cpus),
        "inherited_cpu_ids": affinity,
        "online_cpu_list": online_cpus,
        "cpu_models": models,
        "guest_cores": cores,
        "cpu_siblings": siblings,
        "sibling_groups": groups,
        "resource_limits": resource_limits(cpus, mounts=mounts),
        "workspace_filesystem": filesystem,
        "interfaces": interfaces,
        "github_actions": runner,
        "unavailable": unavailable,
    }
