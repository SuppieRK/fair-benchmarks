#!/usr/bin/env bash
set -euo pipefail

repository=$1
revision=$2
address=$3
client_key=$4
checkout=$5
public_port=$6
backend_port=$7
lease_seconds=$8
workspace=$9
[[ "$checkout" == /opt/fair-benchmarks && "$workspace" == /home/benchmark/.local/state/fair-benchmarks ]]
tools=/opt/fair-benchmarks-tools
# A previous adapter could have modified a legacy checkout, tools, or login files.
# Provision an unused image for this trust-boundary migration.
[[ ! -e "$checkout" && ! -L "$checkout" && ! -e "$tools" && ! -L "$tools" ]]
[[ "$revision" =~ ^[a-f0-9]{40}$ && "$repository" =~ ^[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+$ ]]
temp=$(mktemp -d)
trap 'rm -rf "$temp"' EXIT

case "$(uname -m)" in
  aarch64)
    architecture=arm64
    python_sha=ca452e51c1efb21148c09f5766757fd6793555903492b6e363b02786cbdcf9ab
    ;;
  x86_64)
    architecture=x64
    python_sha=a945ca657bf4efeac7483c0c82381448d3b651a8d0e49be421c71fd53085cd01
    ;;
  *)
    exit 1
    ;;
esac
export DEBIAN_FRONTEND=noninteractive
apt-get -q update
apt-get -qy install --no-install-recommends uidmap git curl ca-certificates nftables iproute2 sudo

python_dir="$tools/Python/3.15.2/$architecture"
install -d "$python_dir"
curl -fsSL --proto '=https' --proto-redir '=https' --retry 3 "https://github.com/actions/python-versions/releases/download/3.15.2-40340363276/python-3.15.2-linux-24.04-$architecture.tar.gz" -o "$temp/python.tar.gz"
printf '%s  %s\n' "$python_sha" "$temp/python.tar.gz" | sha256sum --check
tar --no-same-owner -xzf "$temp/python.tar.gz" -C "$python_dir"
printf '%s\n' "$python_dir/lib" > /etc/ld.so.conf.d/fair-benchmark-python.conf
ldconfig
"$python_dir/bin/python3.15" -c 'import sys; assert sys.version_info[:3] == (3, 15, 2)'
ln -sfn "$python_dir/bin/python3.15" "$tools/python"

# Reserve two host identities outside the login account. Inside the worker
# namespace they are UID/GID 0 (supervisor) and 1 (serving process).
useradd --create-home --shell /usr/sbin/nologin fairbench-isolate
subuid=$(awk -F: '$1=="fairbench-isolate" && $3>=2 {print $2; exit}' /etc/subuid)
subgid=$(awk -F: '$1=="fairbench-isolate" && $3>=2 {print $2; exit}' /etc/subgid)
[[ "$subuid" =~ ^[0-9]+$ && "$subgid" =~ ^[0-9]+$ ]]
# newuidmap/newgidmap check the caller's delegation even for root.
uid_range="$subuid-$((subuid + 1))"
gid_range="$subgid-$((subgid + 1))"
usermod --add-subuids "$uid_range" --add-subgids "$gid_range" root
install -d -m 755 /etc/fair-benchmarks "$checkout"
printf '%s %s\n' "$subuid" "$subgid" > /etc/fair-benchmarks/subids
install -d -o root -g root -m 711 /home/benchmark /home/benchmark/.local /home/benchmark/.local/state
install -d -o "$subuid" -g "$subgid" -m 711 "$workspace"
install -d -o root -g root -m 755 /home/benchmark/.ssh
git -C "$checkout" init
git -C "$checkout" fetch --no-tags --depth=1 "https://github.com/$repository.git" "$revision"
git -C "$checkout" checkout --detach FETCH_HEAD
[[ "$(git -C "$checkout" rev-parse HEAD)" == "$revision" ]]

cd "$checkout"
"$tools/python" -B -m harness.target_updates mask
"$tools/python" -B - <<'PYTHON'
from pathlib import Path
from harness.tracer_install import install_strace
install_strace(Path("/opt/fair-benchmarks-tools"))
PYTHON

cat > "$tools/benchmark-python" <<'WRAPPER'
#!/usr/bin/env bash
set -euo pipefail
export PILOT_DOWNLOAD_TRACE=/opt/fair-benchmarks-tools/strace/usr/bin/strace
export BENCHMARK_TARGET_OS_PROFILE=managed-ubuntu
export PYTHONNOUSERSITE=1
export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=safe.directory GIT_CONFIG_VALUE_0=/opt/fair-benchmarks GIT_NO_REPLACE_OBJECTS=1
export PATH=/usr/bin:/bin
exec /opt/fair-benchmarks-tools/python "$@"
WRAPPER
chmod 755 "$tools/benchmark-python"
runuser -u benchmark -- "$tools/benchmark-python" -V

install -d -m 755 /etc/fair-benchmarks
install -m 755 "$checkout/.github/scripts/install-benchmark-route.sh" "$tools/install-route"
install -m 755 "$checkout/.github/scripts/prepare-benchmark-target.py" "$tools/prepare-target"
cat > /etc/systemd/system/fair-benchmarks-route.service <<EOF
[Unit]
Description=Install the benchmark target transport
Wants=network-online.target
After=network-online.target
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=$tools/install-route $address $public_port $backend_port
[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now fair-benchmarks-route.service
printf '%s\n' "$repository" > /etc/fair-benchmarks/repository
printf 'cd %s && exec %s/benchmark-python -B -m harness.target_worker\n' "$checkout" "$tools" > /etc/fair-benchmarks/worker-command
"$tools/prepare-target" --installation-manifest > /etc/fair-benchmarks/installation.sha256
printf '%s\n' "$lease_seconds" > /etc/fair-benchmarks/lease-seconds
cat > /usr/local/sbin/fairbench-allow-client <<'PY'
#!/usr/bin/python3
from ipaddress import IPv4Address
from pathlib import Path
from subprocess import DEVNULL, run
from sys import argv

address = IPv4Address(argv[1])
if not address.is_global:
    raise SystemExit("Expected publicly routed SSH peer")
nft = ["/usr/sbin/nft"]
lease = int(Path("/etc/fair-benchmarks/lease-seconds").read_text())
run(nft + [f"delete element ip fairbench clients {{ {address} }}"], stderr=DEVNULL, check=False)
run(nft + [f"add element ip fairbench clients {{ {address} timeout {lease}s }}"], check=True)
PY
cat > "$tools/serve-target" <<'SERVE'
#!/usr/bin/env bash
set -euo pipefail
[[ $# == 0 ]]
tools=/opt/fair-benchmarks-tools
"$tools/prepare-target" --verify
read -r uid gid < /etc/fair-benchmarks/subids
workspace=/home/benchmark/.local/state/fair-benchmarks
# systemd owns teardown of all descendants, including disconnected sessions.
exec systemd-run --quiet --pipe --wait --collect --service-type=exec \
  --property=ProtectSystem=strict --property=ReadWritePaths="$workspace" \
  --property=PrivateTmp=yes --property=PrivateDevices=yes --property=TemporaryFileSystem=/dev/shm \
  --property=NoNewPrivileges=yes --property=RestrictSUIDSGID=yes \
  --property=WorkingDirectory=/opt/fair-benchmarks \
  --setenv=BENCHMARK_ISOLATED_WORKSPACE="$workspace" \
  /usr/bin/setpriv --clear-groups /usr/bin/unshare --map-users="0:$uid:2" \
  --map-groups="0:$gid:2" --setuid=0 --setgid=0 --pid --fork --kill-child --mount-proc \
  "$tools/benchmark-python" -B -m harness.target_worker
SERVE
chmod 755 /usr/local/sbin/fairbench-allow-client "$tools/serve-target"
printf '%s\n' "benchmark ALL=(root) NOPASSWD: /usr/local/sbin/fairbench-allow-client, $tools/serve-target, $tools/prepare-target ^[0-9a-f]{40}$" > /etc/sudoers.d/fair-benchmarks
chmod 440 /etc/sudoers.d/fair-benchmarks
visudo -c -q

cat > "$tools/benchmark-control" <<'CONTROL'
#!/usr/bin/env bash
set -euo pipefail
read -r peer _ <<< "$SSH_CONNECTION"
allowed=$(cat /etc/fair-benchmarks/worker-command)
case "$SSH_ORIGINAL_COMMAND" in
  "$allowed")
    sudo -n /usr/local/sbin/fairbench-allow-client "$peer"
    exec flock --shared /etc/fair-benchmarks/worker.lock sudo -n /opt/fair-benchmarks-tools/serve-target
    ;;
  "fair-benchmarks-prepare "*)
    revision=${SSH_ORIGINAL_COMMAND#fair-benchmarks-prepare }
    [[ "$revision" =~ ^[a-f0-9]{40}$ ]]
    exec flock --exclusive /etc/fair-benchmarks/worker.lock sudo -n /opt/fair-benchmarks-tools/prepare-target "$revision"
    ;;
  fair-benchmarks-preflight)
    cat /etc/fair-benchmarks/ready
    ;;
  *)
    exit 126
    ;;
esac
CONTROL
chmod 755 "$tools/benchmark-control"
touch /etc/fair-benchmarks/worker.lock
printf 'restrict,command="%s/benchmark-control" %s\n' "$tools" "$client_key" > /home/benchmark/.ssh/authorized_keys
chown root:root /home/benchmark/.ssh/authorized_keys
chmod 644 /home/benchmark/.ssh/authorized_keys
printf '%s\n' "$revision" > /etc/fair-benchmarks/ready
