#!/usr/bin/env bash
set -euo pipefail

case "$1" in
    amd64) arch=x86_64; hash=66f8dd3a0394761556339117f8bb5123bddefd44e087af2a72ec22b0bd08d514 ;;
    arm64) arch=aarch64; hash=711a69576a2ff473fb01a90ffafb571c2ed019e55479d7ae71b12c2eadeb7011 ;;
    *) printf 'Unsupported websocat architecture: %s\n' "$1" >&2; exit 2 ;;
esac
binary=$(mktemp)
trap 'rm -f -- "$binary"' EXIT
url="https://github.com/vi/websocat/releases/download/v1.14.1/websocat.$arch-unknown-linux-musl"
if ! curl --proto '=https' --proto-redir '=https' --fail --location --retry 3 --output "$binary" "$url"; then
    # Get a fresh release redirect if GitHub serves an expired asset URL.
    curl --proto '=https' --proto-redir '=https' --fail --location --output "$binary" "$url?retry=$RANDOM"
fi
printf '%s  %s\n' "$hash" "$binary" | sha256sum --check --strict
install -m 0755 "$binary" /usr/local/bin/websocat
