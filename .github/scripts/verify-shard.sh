#!/usr/bin/env bash
set -euo pipefail

language=$1
adapters=$(jq -er '.[]' <<< "$2")
failed=0

verify_adapter() {
    local adapter=$1 check
    local -a options
    for check in startup health json upload download catalog webhook websocket; do
        case "$check" in
            startup) options=(--startup) ;;
            *) options=(--scenario "$check") ;;
        esac
        printf '\n::group::%s/%s %s\n' "$language" "$adapter" "$check"
        bash bench verify --language "$language" --adapter "$adapter" \
            "${options[@]}" --out "$RUNNER_TEMP/conformance/$adapter" || {
            printf '::endgroup::\n'
            return 1
        }
        printf '::endgroup::\n'
    done
    bash .github/scripts/coverage.sh report "$language" "$adapter"
}

while IFS= read -r adapter; do
    if ! verify_adapter "$adapter"; then
        printf 'Conformance or coverage failed for %s/%s\n' "$language" "$adapter" >&2
        failed=1
    fi
done <<< "$adapters"
exit "$failed"
