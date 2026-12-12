#!/usr/bin/env bash
# Exercise the same kernel UID/GID mappings and process launch used on a managed VM.
set -euo pipefail
root=$(sudo mktemp -d /opt/fairbench-ci.XXXXXXXX)
sudo chown "$(id -u):$(id -g)" "$root"
trap 'sudo rm -rf -- "$root"' EXIT
uid=$(awk -F: -v user="$(id -un)" '$1==user && $3>=2 {print $2; exit}' /etc/subuid)
gid=$(awk -F: -v user="$(id -gn)" '$1==user && $3>=2 {print $2; exit}' /etc/subgid)
# Choose unused IDs on an ephemeral CI runner without subordinate ranges.
uid=${uid:-200000}
gid=${gid:-200000}
printf 'root:%s:2\n' "$uid" | sudo tee -a /etc/subuid >/dev/null
printf 'root:%s:2\n' "$gid" | sudo tee -a /etc/subgid >/dev/null
mkdir "$root/state"
sudo setfacl -b -k -- "$root/state"
chmod 0711 "$root/state"
mkdir "$root/state/spool"
printf 'reviewed\n' > "$root/checkout-proof"
cp harness/target_isolation.py "$root"
chmod 755 "$root"
sudo chown -R "$uid:$gid" "$root/state"
sudo bash harness/managed-worker.sh "$root/state" "$root" "$uid" "$gid" \
  python3 -I -B - "$root" <<'PY'
import os
from pathlib import Path
import runpy
import subprocess
import sys
root = Path(sys.argv[1])
policy = runpy.run_path(str(root / "target_isolation.py"))
state = root / "state"
proof = state / "harness-evidence"
proof.write_text("original")
metadata = proof.stat()
assert metadata.st_uid == 0 and not metadata.st_mode & 0o022, (metadata, os.listxattr(proof))
code = """
import os, resource, sys
from pathlib import Path
assert os.geteuid() == 1
assert resource.getrlimit(resource.RLIMIT_NOFILE) == (65536, 65536)
root = Path(sys.argv[1])
(root / "state/spool/upload").write_text("adapter")
for path in [root / "checkout-proof", root / "target_isolation.py", root / "state/harness-evidence"]:
    try:
        path.write_text("unexpected")
    except OSError as error:
        assert error.errno in {13, 30}, error
        continue
    raise AssertionError(path)
"""
cmd = policy["workload_command"]([sys.executable, "-I", "-c", code, root], (state / "spool",))
# Exercise the same cross-UID procfs and tracing access used by conformance.
with subprocess.Popen(policy["workload_command"](
    [sys.executable, "-I", "-c", "print('ready', flush=True); input()"], (),
), stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as worker:
    try:
        assert worker.stdout.readline().strip() == "ready"
        proc = Path("/proc") / str(worker.pid)
        assert (proc / "maps").read_text()
        assert "flags:" in (proc / "fdinfo/1").read_text()
    finally:
        worker.communicate("\n", timeout=5)

trace = state / "trace.log"
subprocess.run(["/usr/bin/strace", "-qq", "-e", "trace=execve", "-o", str(trace), *cmd], check=True)
assert "execve(" in trace.read_text()
assert proof.read_text() == "original"
assert (state / "spool/upload").read_text() == "adapter"
PY
