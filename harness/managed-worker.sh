#!/usr/bin/env bash
# Called by the root-owned target launcher after it verifies the checkout.
set -euo pipefail
workspace=$1 checkout=$2 uid=$3 gid=$4
shift 4
# An inherited default ACL overrides the umask on newly created evidence.
extended_acl=$(getfacl --absolute-names --omit-header --skip-base -- "$workspace")
if [[ -n "$extended_acl" || $(stat --format=%a -- "$workspace") != 711 ]]; then
  echo "Expected a private benchmark workspace with mode 0711 and no extended ACL" >&2
  exit 1
fi
# systemd owns teardown of all descendants, including disconnected sessions.
# Leave room for both persistent client sockets and files opened while serving them.
exec systemd-run --quiet --pipe --wait --collect --service-type=exec \
  --property=LimitNOFILE=65536 \
  --property=UMask=0022 --property=ProtectSystem=strict --property=ReadWritePaths="$workspace" \
  --property=PrivateTmp=yes --property=PrivateDevices=yes --property=TemporaryFileSystem=/dev/shm \
  --property=NoNewPrivileges=yes --property=RestrictSUIDSGID=yes \
  --property=WorkingDirectory="$checkout" \
  --setenv=BENCHMARK_ISOLATED_WORKSPACE="$workspace" \
  /usr/bin/setpriv --clear-groups /usr/bin/unshare --map-users="0:$uid:2" \
  --map-groups="0:$gid:2" --setuid=0 --setgid=0 --pid --fork --kill-child --mount-proc \
  "$@"
