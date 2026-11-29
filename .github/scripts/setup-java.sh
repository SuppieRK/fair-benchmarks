#!/usr/bin/env bash
set -euo pipefail

jdk="$RUNNER_TEMP/temurin-27"
archive="$RUNNER_TEMP/temurin-27.tar.gz"
curl --proto "=https" --proto-redir "=https" --fail --location --retry 3 --output "$archive" \
    'https://github.com/adoptium/temurin27-binaries/releases/download/jdk-27.0.1.1%2B4/OpenJDK27U-jdk_x64_linux_hotspot_27.0.1.1_4.tar.gz'
printf '%s  %s\n' 005e57ee860978acfeeff1be2b30f770664fe2b941e9b803c61c76992086d107 "$archive" |
    sha256sum --check --strict
mkdir -p "$jdk"
tar -xzf "$archive" --strip-components=1 -C "$jdk"
printf '%s\n' "JAVA_HOME=$jdk" "PILOT_JAVA_HOME=$jdk" >> "$GITHUB_ENV"
printf '%s\n' "$jdk/bin" >> "$GITHUB_PATH"
