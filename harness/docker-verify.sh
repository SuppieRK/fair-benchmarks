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
    # Keep logs and responses for successful uploads and retain all artifacts on failure.
    find . -type d \( -name build -o -name fixtures \) -prune -o \
        \( -type d -name evidence -prune -o -type f -name check.log \) -print0 |
        while IFS= read -r -d '' path; do
            status="$path/verification-status"
            if [[ -f $path/upload-status ]]; then status="$path/upload-status"; fi
            if [[ -d $path/shellspec/upload-cases ]] && grep -Fxq passed "$status"; then
                tar -cf - --exclude="$path/shellspec/uploads" --exclude="$path/shellspec/upload-cases/pattern" \
                    --exclude="$path/shellspec/upload-cases/*.file" --exclude="$path/shellspec/upload-cases/*.request" \
                    -- "$path" | tar -xf - -C "$export_dir"
            else
                cp -R --parents --target-directory="$export_dir" -- "$path"
            fi
        done
)
chown -hR -- "$owner" "$export_dir"
printf 'Host evidence: benchmark-results/%s\n' "${export_dir##*/}"
exit "$result"
