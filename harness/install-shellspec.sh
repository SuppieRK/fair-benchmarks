#!/usr/bin/env bash
set -euo pipefail

archive=$(mktemp)
trap 'rm -f -- "$archive"' EXIT
curl --proto '=https' --proto-redir '=https' --fail --location --retry 3 --output "$archive" \
    https://github.com/shellspec/shellspec/releases/download/0.28.1/shellspec-dist.tar.gz
printf '%s  %s\n' 350d3de04ba61505c54eda31a3c2ee912700f1758b1a80a284bc08fd8b6c5992 "$archive" | sha256sum --check --strict
mkdir -p /opt/shellspec
tar -xzf "$archive" --strip-components=1 -C /opt/shellspec
