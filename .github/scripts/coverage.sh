#!/usr/bin/env bash
set -euo pipefail

mode=$1
language=$2
tools="$RUNNER_TEMP/coverage-tools"
if [[ $mode == report ]]; then
    adapter=$3
    results="$RUNNER_TEMP/conformance/$adapter"
    reports="$RUNNER_TEMP/coverage-reports/$language/$adapter"
fi

case "$mode/$language" in
    setup/java)
        archive="$tools/jacoco.zip"
        mkdir -p "$tools"
        curl --proto '=https' --proto-redir '=https' --fail --location --retry 3 --output "$archive" \
            https://github.com/jacoco/jacoco/releases/download/v0.8.16/jacoco-0.8.16.zip
        printf '%s  %s\n' a7b90535b30a7159dab62d8db0b276ed1f7bc73b7c2354d314503cd34b9c00ba "$archive" |
            sha256sum --check --strict
        unzip -jq "$archive" lib/jacocoagent.jar lib/jacococli.jar -d "$tools"
        printf 'PILOT_JACOCO_AGENT=%s/jacocoagent.jar\n' "$tools" >> "$GITHUB_ENV"
        ;;
    setup/python)
        python3 -m venv "$tools/python"
        "$tools/python/bin/python" -m pip install --only-binary=:all: --no-deps coverage==7.17.5
        packages=$("$tools/python/bin/python" -Ic 'import sysconfig; print(sysconfig.get_path("purelib"))')
        printf 'PILOT_PYTHON_COVERAGE=%s\n' "$packages" >> "$GITHUB_ENV"
        ;;
    report/java)
        executions=("$results"/verify-*/evidence/shellspec/jacoco.exec)
        classes=("$results"/verify-*/build/classes)
        mkdir -p "$reports"
        java -jar "$tools/jacococli.jar" report "${executions[@]}" \
            --classfiles "${classes[0]}" --xml "$reports/jacoco.xml"
        ;;
    report/python)
        coverage="$tools/python/bin/coverage"
        mkdir -p "$reports"
        "$coverage" combine --data-file "$reports/.coverage" "$results"/verify-*/evidence/shellspec
        "$coverage" xml --data-file "$reports/.coverage" -o "$reports/python.xml"
        ;;
    *) printf 'Unknown coverage operation %s/%s\n' "$mode" "$language" >&2; exit 2 ;;
esac
