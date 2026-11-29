#!/usr/bin/env bash
set -euo pipefail

language=$1
shift
output=/output
owner=$(stat --format='%u:%g' /checkout-owner)
if [[ ${owner%:*} != 0 && $(stat --format='%u' "$output") == 0 &&
      -z $(find "$output" -mindepth 1 -maxdepth 1 -print -quit) ]]; then
    # Docker creates the bind source as root on a fresh Linux checkout.
    chown -- "$owner" "$output"
fi

export_dir=$(mktemp -d "$output/conformance-$language.XXXXXX")
printf 'Host evidence: benchmark-results/%s\n' "${export_dir##*/}"
# Keep builds, file operations and adapter processes on the container's Linux filesystem.
scratch=/workspace/benchmark-results
result=0
runuser --user benchmark -- bash bench verify --language "$language" "$@" --out "$scratch" || result=$?

(
    cd -- "$scratch"
    # Export complete logs and probe evidence while leaving build outputs in the container.
    find . -type d \( -name build -o -name fixtures \) -prune -o \
        \( -type d -name evidence -prune -o -type f -name check.log \) \
        -exec cp -R --parents --target-directory="$export_dir" -- {} +
)
chown -hR -- "$owner" "$export_dir"
printf 'Host evidence: benchmark-results/%s\n' "${export_dir##*/}"
exit "$result"
