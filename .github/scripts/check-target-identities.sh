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
mkdir "$root/state" "$root/state/spool"
printf 'reviewed\n' > "$root/checkout-proof"
cp harness/target_isolation.py "$root"
chmod 755 "$root"
sudo chown -R "$uid:$gid" "$root/state"
sudo systemd-run --quiet --pipe --wait --collect --service-type=exec \
  --property=ProtectSystem=strict --property=ReadWritePaths="$root/state" \
  --property=PrivateTmp=yes --property=PrivateDevices=yes --property=TemporaryFileSystem=/dev/shm \
  --property=NoNewPrivileges=yes --property=RestrictSUIDSGID=yes \
  --setenv=BENCHMARK_ISOLATED_WORKSPACE="$root/state" \
  setpriv --clear-groups unshare --map-users="0:$uid:2" --map-groups="0:$gid:2" \
  --setuid=0 --setgid=0 --pid --fork --kill-child --mount-proc \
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
code = """
import os, sys
from pathlib import Path
assert os.geteuid() == 1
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
subprocess.run(cmd, check=True)
assert proof.read_text() == "original"
assert (state / "spool/upload").read_text() == "adapter"
PY
