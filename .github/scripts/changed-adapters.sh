#!/usr/bin/env bash
set -euo pipefail

all=0
declare -A selected=() shared=()
if (( $# == 0 )); then
    all=1
else
    changes=$(mktemp)
    trap 'rm -f -- "$changes"' EXIT
    git diff --name-only --no-renames -z "$1" "$2" -- > "$changes"
    while IFS= read -r -d '' path; do
        case "$path" in
            bench|harness/*|.gitattributes|.github/scripts/*|.github/workflows/ci.yml)
                all=1 ;;
            java/*|python/*)
                language=${path%%/*}
                relative=${path#*/}
                adapter=${relative%%/*}
                if [[ -f java/$adapter/pom.xml && $language == java ]] ||
                    [[ -f python/$adapter/requirements.txt && $language == python ]]; then
                    selected[$language/$adapter]=1
                else
                    shared[$language]=1
                fi ;;
            *) ;;
        esac
    done < "$changes"
fi

for manifest in java/*/pom.xml python/*/requirements.txt; do
    [[ -f $manifest ]] || continue
    path=${manifest%/*}
    language=${path%%/*}
    if (( all )) || [[ ${shared[$language]:-0} == 1 || ${selected[$path]:-0} == 1 ]]; then
        printf '%s\t%s\n' "$language" "${path#*/}"
    fi
done | jq -Rnc '
    20 as $batch_size |
    [inputs | split("\t")] | group_by(.[0]) |
    {include: [
        .[] | .[0][0] as $language | map(.[1]) as $adapters |
        range(0; ($adapters | length); $batch_size) as $start |
        {language: $language, shard: ($start / $batch_size + 1),
         adapters: $adapters[$start:($start + $batch_size)]}
    ]}
'
