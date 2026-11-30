#!/usr/bin/env bash
set -euo pipefail

destination=$1
version=v0.9.0
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
archive="$scratch/shellcheck.tar.xz"
url="https://github.com/koalaman/shellcheck/releases/download/$version/shellcheck-$version.linux.x86_64.tar.xz"
if ! curl --proto '=https' --proto-redir '=https' --fail --location --retry 3 --output "$archive" "$url"; then
    # Get a fresh release redirect if GitHub serves an expired asset URL.
    curl --proto '=https' --proto-redir '=https' --fail --location --output "$archive" "$url?retry=$RANDOM"
fi
printf '%s  %s\n' 700324c6dd0ebea0117591c6cc9d7350d9c7c5c287acbad7630fa17b1d4d9e2f "$archive" |
    sha256sum --check --strict
tar -xJf "$archive" -C "$scratch" "shellcheck-$version/shellcheck"
install -m 0755 "$scratch/shellcheck-$version/shellcheck" "$destination"
