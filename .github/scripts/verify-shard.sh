#!/usr/bin/env bash
set -euo pipefail

language=$1
adapters=$(jq -er '.[]' <<< "$2")
failed=0

while IFS= read -r adapter; do
    if ! bash bench verify --all --language "$language" --adapter "$adapter" \
        --out "$RUNNER_TEMP/conformance/$adapter" ||
        ! bash .github/scripts/coverage.sh report "$language" "$adapter"; then
        printf 'Conformance or coverage failed for %s/%s\n' "$language" "$adapter" >&2
        failed=1
    fi
done <<< "$adapters"
exit "$failed"
