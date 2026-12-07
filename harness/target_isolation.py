"""Access policy for a worker in the dedicated two-UID Linux user namespace."""

import os
from pathlib import Path

WORKSPACE_ENV = "BENCHMARK_ISOLATED_WORKSPACE"
PROFILE = "separate-uid-v1"


def isolated_workspace():
    location = os.environ.get(WORKSPACE_ENV)
    if not location:
        return None
    if os.getuid() != 0 or os.getgid() != 0:
        raise ValueError("Isolated worker requires its supervisor identity")
    for kind in ("uid", "gid"):
        mapping = Path(f"/proc/self/{kind}_map").read_text().split()
        if len(mapping) != 3 or mapping[0] != "0" or int(mapping[1]) < 1 or mapping[2] != "2":
            raise ValueError("Expected separate mapped controller and workload identities")
    return Path(location)


def workload_command(command, writable):
    if not isolated_workspace():
        return command
    for path in writable:
        if path.is_symlink() or not path.is_dir():
            raise ValueError("Expected a private workload directory")
        os.chown(path, 1, 1, follow_symlinks=False)
        path.chmod(0o700)
    # Only the trusted tracer, when present, stays under the supervisor UID.
    return [
        "/usr/bin/setpriv",
        "--reuid=1",
        "--regid=1",
        "--clear-groups",
        "--no-new-privs",
        "--inh-caps=-all",
        "--ambient-caps=-all",
        *command,
    ]
