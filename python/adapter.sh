#!/usr/bin/env bash

check_adapter_dependencies() {
    local adapter_dir=$1 build=$2 evidence=$3
    local interpreter="${PILOT_PYTHON:-python3}" requirements="$adapter_dir/requirements.txt"
    local python="$build/venv/bin/python" report="$evidence/runtime-dependencies.json"
    if [[ $("$interpreter" -I -c 'import platform; print(platform.python_implementation(), platform.python_version())') != 'CPython 3.15.2' ]]; then
        printf 'Use Linux CPython 3.15.2 for Python submissions.\n' >&2
        return 1
    fi
    if [[ ! -s $requirements ]] || grep -Eqv '^[a-z0-9]+(-[a-z0-9]+)*==[0-9]+(\.[0-9]+)+$' "$requirements"; then
        printf 'Expected one exact package version per line in %s\n' "$requirements" >&2
        return 1
    fi

    {
        "$interpreter" -I -m venv "$build/venv"
        "$python" -Im pip --isolated --disable-pip-version-check install --only-binary=:all: --no-deps \
            --report "$report" --requirement "$requirements"
        "$python" -Im pip --isolated --disable-pip-version-check check
        "$python" -Im pip --isolated --disable-pip-version-check list --exclude pip --format=json \
            > "$build/installed.json"
    } > "$evidence/dependency-resolution.log" 2>&1
    jq -r '.[] | "\(.name | ascii_downcase | gsub("[-_.]+"; "-"))==\(.version)"' "$build/installed.json" |
        LC_ALL=C sort > "$build/installed.txt"
    if ! LC_ALL=C sort "$requirements" | diff -u - "$build/installed.txt" >&2; then
        printf 'Installed Python packages differ from the approved requirements\n' >&2
        return 1
    fi
    jq -er '.install[] | .download_info.archive_info.hashes.sha256 as $hash |
        if $hash | test("^[0-9a-f]{64}$") then "\(.metadata.name)==\(.metadata.version)  \($hash)"
        else error("Missing wheel hash for \(.metadata.name)") end' "$report" |
        LC_ALL=C sort > "$evidence/runtime-artifacts.txt"
    # Used by the benchmark driver when it writes the run manifest.
    # shellcheck disable=SC2034
    adapter_version=$(jq -er --arg adapter "${adapter_dir##*/}" '
        .[] | select((.name | ascii_downcase) == $adapter) | .version' "$build/installed.json")
}

build_adapter() {
    local adapter_dir=$1 build=$2 evidence=$3
    export BENCH_PYTHON="$build/venv/bin/python"
    export BENCH_PYTHON_ENTRY="$build/app.py"
    export BENCH_PYTHON_SOURCE="$adapter_dir/app.py"
    cp "$BENCH_PYTHON_SOURCE" "$BENCH_PYTHON_ENTRY"
    "$BENCH_PYTHON" -Im py_compile "$BENCH_PYTHON_ENTRY" > "$evidence/build.log" 2>&1
    jq -n --arg version "$("$BENCH_PYTHON" -IV)" \
        '{language:"python",version:$version,flags:["-I"]}' > "$evidence/runtime-profile.json"
}

launch_adapter() {
    unset AIOHTTP_NOSENDFILE
    local -a command=("$BENCH_PYTHON" -I "$BENCH_PYTHON_ENTRY")
    if [[ -n ${BENCH_PYTHON_COVERAGE:-} ]]; then
        command=("$BENCH_PYTHON" -I "${BENCH_DRIVER%/*}/harness/coverage-python.py"
            "$BENCH_PYTHON_COVERAGE" "$BENCH_CONTEXT/.coverage" "$BENCH_PYTHON_SOURCE")
    fi
    if [[ -n ${BENCH_DOWNLOAD_TRACER:-} ]]; then
        trace_download_adapter "${command[@]}"
        return
    fi
    exec "${command[@]}"
}
