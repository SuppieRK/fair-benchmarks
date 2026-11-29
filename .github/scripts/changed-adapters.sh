#!/usr/bin/env bash
set -euo pipefail

all=0
java=0
python=0
declare -A selected=()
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
            java/common/*|java/*)
                relative=${path#java/}
                adapter=${relative%%/*}
                if [[ -f java/$adapter/pom.xml ]]; then
                    selected[java/$adapter]=1
                else
                    java=1
                fi ;;
            python/*)
                relative=${path#python/}
                adapter=${relative%%/*}
                if [[ -f python/$adapter/requirements.txt ]]; then
                    selected[python/$adapter]=1
                else
                    python=1
                fi ;;
        esac
    done < "$changes"
fi

for manifest in java/*/pom.xml python/*/requirements.txt; do
    [[ -f $manifest ]] || continue
    path=${manifest%/*}
    language=${path%%/*}
    adapter=${path#*/}
    if (( all )) || [[ $language == java && $java == 1 ]] || [[ $language == python && $python == 1 ]] ||
        [[ ${selected[$path]:-0} == 1 ]]; then
        printf '%s\t%s\n' "$language" "$adapter"
    fi
done | jq -Rnc '[inputs | split("\t") | {language:.[0], adapter:.[1]}] | {include:.}'
