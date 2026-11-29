#!/usr/bin/env bash
set -euo pipefail

adapter_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
git -C "$work" init --quiet
git -C "$work" fetch --quiet --depth 1 https://github.com/SuppieRK/Shoostr ea69e53bfbeed67a649e92172a26fc9af3eee523
git -C "$work" checkout --quiet --detach FETCH_HEAD
git -C "$work" apply "$adapter_dir/upstream-content-type.patch"
cd "$work"
bash ./gradlew --no-daemon "-Dmaven.repo.local=${MAVEN_LOCAL_REPOSITORY:-$HOME/.m2/repository}" \
    :http:publishToMavenLocal :core:publishToMavenLocal
