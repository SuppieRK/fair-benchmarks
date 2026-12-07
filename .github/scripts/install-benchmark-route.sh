#!/usr/bin/env bash
set -euo pipefail

address=$1
public_port=$2
backend_port=$3
temp=$(mktemp -d)
trap 'rm -rf "$temp"' EXIT
device=$(ip -o -4 route show default | awk '{print $5; exit}')
[[ -n "$device" ]]
install -d -m 755 /etc/fair-benchmarks
cat > "$temp/transport.nft" <<EOF
table ip fairbench {
    set clients {
        type ipv4_addr
        flags timeout
    }
    chain inbound {
        type filter hook prerouting priority raw; policy accept;
        iifname "$device" ip saddr 127.0.0.0/8 drop
        iifname "$device" ip daddr 127.0.0.0/8 drop
        iifname "$device" ip daddr $address tcp dport $public_port ip saddr != @clients drop
    }
    chain workload {
        type nat hook prerouting priority dstnat; policy accept;
        iifname "$device" ip daddr $address tcp dport $public_port dnat to 127.0.0.1:$backend_port
    }
}
EOF
sysctl -w "net.ipv4.conf.$device.route_localnet=1"
nft -f "$temp/transport.nft"
