"""Stop automatic Ubuntu package updates on a dedicated benchmark target."""

import subprocess
import sys
from pathlib import Path

APT_UNITS = (
    "apt-daily.timer",
    "apt-daily-upgrade.timer",
    "apt-daily.service",
    "apt-daily-upgrade.service",
    "unattended-upgrades.service",
)
UPDATE_PROCESSES = {"apt", "apt-get", "dpkg", "unattended-upgrade", "apt.systemd.daily", "snapd"}


def updater_units():
    output = subprocess.check_output(
        [
            "systemctl",
            "list-unit-files",
            "--no-legend",
            "--no-pager",
            *APT_UNITS,
            "snapd.*",
        ],
        text=True,
    )
    return [line.split()[0] for line in output.splitlines() if line.strip()]


def check_updates(proc=Path("/proc")):
    for unit in updater_units():
        state = subprocess.run(
            ["systemctl", "show", "--property=LoadState,ActiveState,UnitFileState", unit],
            text=True,
            capture_output=True,
            check=False,
        )
        fields = {
            key: value for key, value in (line.split("=", 1) for line in state.stdout.splitlines())
        }
        if fields.get("LoadState") == "not-found" and fields.get("ActiveState") == "inactive":
            continue
        if state.returncode or (
            fields.get("LoadState"),
            fields.get("ActiveState"),
            fields.get("UnitFileState"),
        ) != ("masked", "inactive", "masked"):
            raise ValueError(f"Ubuntu update unit must be masked and inactive: {unit}")
    for path in proc.glob("[0-9]*/cmdline"):
        try:
            args = path.read_bytes().split(b"\0")
        except FileNotFoundError, ProcessLookupError, PermissionError:
            continue
        if any(Path(arg.decode(errors="replace")).name in UPDATE_PROCESSES for arg in args[:2]):
            raise ValueError("A package updater is running on the benchmark target")


if __name__ == "__main__":
    if sys.argv[1:] == ["mask"]:
        if units := updater_units():
            subprocess.run(["systemctl", "mask", "--now", *units], check=True)
    elif sys.argv[1:] != ["check"]:
        sys.exit("Expected mask or check")
    check_updates()
