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
apt-get -qy install --no-install-recommends git curl ca-certificates nftables iproute2 sudo

python_dir="$tools/Python/3.15.2/$architecture"
install -d "$python_dir"
curl -fsSL --proto '=https' --proto-redir '=https' --retry 3 "https://github.com/actions/python-versions/releases/download/3.15.2-40340363276/python-3.15.2-linux-24.04-$architecture.tar.gz" -o "$temp/python.tar.gz"
printf '%s  %s\n' "$python_sha" "$temp/python.tar.gz" | sha256sum --check
tar --no-same-owner -xzf "$temp/python.tar.gz" -C "$python_dir"
printf '%s\n' "$python_dir/lib" > /etc/ld.so.conf.d/fair-benchmark-python.conf
ldconfig
"$python_dir/bin/python3.15" -c 'import sys; assert sys.version_info[:3] == (3, 15, 2)'
ln -sfn "$python_dir/bin/python3.15" "$tools/python"

install -d -o benchmark -g benchmark -m 755 "$checkout"
install -d -o benchmark -g benchmark -m 700 "$workspace" /home/benchmark/.ssh
runuser -u benchmark -- git -C "$checkout" init
runuser -u benchmark -- git -C "$checkout" fetch --no-tags --depth=1 "https://github.com/$repository.git" "$revision"
runuser -u benchmark -- git -C "$checkout" checkout --detach FETCH_HEAD
[[ "$(runuser -u benchmark -- git -C "$checkout" rev-parse HEAD)" == "$revision" ]]
[[ -z "$(runuser -u benchmark -- git -C "$checkout" status --porcelain)" ]]

cd "$checkout"
"$tools/python" -B -m harness.target_updates mask
"$tools/python" -B - <<'PYTHON'
from pathlib import Path
from harness.automation import install_strace
install_strace(Path("/opt/fair-benchmarks-tools"))
PYTHON

cat > "$tools/benchmark-python" <<'WRAPPER'
#!/usr/bin/env bash
set -euo pipefail
export PILOT_DOWNLOAD_TRACE=/opt/fair-benchmarks-tools/strace/usr/bin/strace
export BENCHMARK_TARGET_OS_PROFILE=managed-ubuntu
export PYTHONNOUSERSITE=1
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
sha256sum "$tools/strace/usr/bin/strace" .python-version harness/automation.py harness/target_updates.py .github/scripts/{bootstrap-benchmark-target.sh,prepare-benchmark-target.py,install-benchmark-route.sh} > /etc/fair-benchmarks/installation.sha256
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
chmod 755 /usr/local/sbin/fairbench-allow-client
printf '%s\n' 'benchmark ALL=(root) NOPASSWD: /usr/local/sbin/fairbench-allow-client' > /etc/sudoers.d/fair-benchmarks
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
    exec /bin/bash -c "$allowed"
    ;;
  "fair-benchmarks-prepare "*)
    revision=${SSH_ORIGINAL_COMMAND#fair-benchmarks-prepare }
    [[ "$revision" =~ ^[a-f0-9]{40}$ ]]
    exec /opt/fair-benchmarks-tools/prepare-target "$revision"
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
printf 'restrict,command="%s/benchmark-control" %s\n' "$tools" "$client_key" > /home/benchmark/.ssh/authorized_keys
chown benchmark:benchmark /home/benchmark/.ssh/authorized_keys
chmod 600 /home/benchmark/.ssh/authorized_keys
printf '%s\n' "$revision" > /etc/fair-benchmarks/ready
