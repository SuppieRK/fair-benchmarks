#!/usr/bin/env bash

source "${BASH_SOURCE[0]%/*}/runtime-policy.sh"

java_flags=(-XX:+UseG1GC)

resolve_java_runtime() {
    local adapter_dir=$1 build=$2 evidence=$3
    mvn -B -ntp -f "$adapter_dir/pom.xml" "-Dbench.build.directory=$build" \
        dependency:build-classpath dependency:tree \
        -DincludeScope=runtime -DoutputType=json \
        "-Dmdep.outputFile=$build/runtime.classpath" "-DoutputFile=$evidence/runtime-dependencies.json" \
        > "$evidence/dependency-resolution.log" 2>&1
}

runtime_inventory() {
    local adapter=$1 classpath=$2 graph=$3 group artifact type classifier version scope coordinate key expected
    local suffix jar hash index i missing=0
    local -a jars
    local -A required=() present=() matched=()
    if ! load_java_runtime_policy "$adapter" required; then
        printf 'No Java runtime dependency policy for %s\n' "$adapter" >&2
        return 1
    fi
    IFS=: read -ra jars <<< "$(<"$classpath")"
    jq -er '.children[] | recurse(.children[]?) | [.groupId,.artifactId,.type,(.classifier // ""),.version,.scope] | join("|")' \
        "$graph" | {
        while IFS='|' read -r group artifact type classifier version scope; do
            coordinate="$group:$artifact"
            key="$coordinate:$type:$classifier:$version:$scope"
            case "$coordinate" in
                com.google.code.gson:*|com.squareup.moshi:*|io.cucumber:*|\
                com.fasterxml.jackson:*|com.fasterxml.jackson.core:jackson-core|\
                com.fasterxml.jackson.core:jackson-databind|com.fasterxml.jackson.module:*|\
                com.fasterxml.jackson.datatype:*|com.fasterxml.jackson.dataformat:*)
                    printf 'Forbidden runtime dependency: %s\n' "$key" >&2
                    return 1 ;;
                *) ;;
            esac
            if [[ $type != jar || -n $classifier || ! $scope =~ ^(compile|runtime)$ ]]; then
                printf 'Unapproved runtime artifact type, classifier or scope: %s\n' "$key" >&2
                return 1
            fi
            expected=${required[$coordinate]:-}
            if [[ -z $expected ]]; then
                printf 'Unexpected runtime dependency for %s: %s\n' "$adapter" "$key" >&2
                return 1
            fi
            if [[ $version != "$expected" ]]; then
                printf 'Unapproved runtime dependency version: %s (expected %s)\n' "$key" "$expected" >&2
                return 1
            fi
            suffix="/${group//./\/}/$artifact/$version/$artifact-$version${classifier:+-$classifier}.jar"
            index=-1
            for i in "${!jars[@]}"; do
                if [[ ${jars[i]} == *"$suffix" ]]; then
                    if (( index >= 0 )); then
                        printf 'Duplicate runtime classpath artifact: %s\n' "$key" >&2
                        return 1
                    fi
                    index=$i
                fi
            done
            if (( index < 0 )) || [[ -v 'matched[$index]' ]]; then
                printf 'Dependency tree does not match the runtime classpath: %s\n' "$key" >&2
                return 1
            fi
            matched[$index]=1
            present[$coordinate]=1
            jar="${jars[index]}"
            hash=$(sha256sum "$jar") || return
            printf '%s  %s\n' "$key" "${hash%% *}"
        done
        if (( ${#matched[@]} != ${#jars[@]} )); then
            printf 'Unexpected paths in the runtime classpath\n' >&2
            return 1
        fi
        for coordinate in "${!required[@]}"; do
            if [[ ! -v 'present[$coordinate]' ]]; then
                printf 'Missing required runtime dependency for %s: %s:%s\n' \
                    "$adapter" "$coordinate" "${required[$coordinate]}" >&2
                missing=1
            fi
        done
        (( missing == 0 ))
    } | LC_ALL=C sort
}

check_adapter_dependencies() {
    local adapter_dir=$1 build=$2 evidence=$3 java_version
    export JAVA_HOME="${PILOT_JAVA_HOME:-${JAVA_HOME:?Set JAVA_HOME to Linux Temurin 27.0.1.1+4}}"
    export PATH="$JAVA_HOME/bin:$PATH"
    unset JDK_JAVA_OPTIONS JAVA_TOOL_OPTIONS _JAVA_OPTIONS CLASSPATH
    java_version=$("$JAVA_HOME/bin/java" -version 2>&1)
    grep -Fq '27.0.1.1+4' <<< "$java_version"
    resolve_java_runtime "$adapter_dir" "$build" "$evidence"
    runtime_inventory "${adapter_dir##*/}" "$build/runtime.classpath" "$evidence/runtime-dependencies.json" \
        > "$evidence/runtime-artifacts.txt"
    # Used by the benchmark driver when it writes the run manifest.
    # shellcheck disable=SC2034
    adapter_version=$(jq -er '.version' "$evidence/runtime-dependencies.json")
}

build_adapter() {
    local adapter_dir=$1 build=$2 evidence=$3
    mvn -B -ntp -f "$adapter_dir/pom.xml" "-Dbench.build.directory=$build" compile \
        > "$evidence/build.log" 2>&1
    runtime_inventory "${adapter_dir##*/}" "$build/runtime.classpath" "$evidence/runtime-dependencies.json" \
        > "$build/runtime-after-compile.txt"
    if ! cmp -s "$evidence/runtime-artifacts.txt" "$build/runtime-after-compile.txt"; then
        printf 'Runtime classpath inventory changed during the build\n' >&2
        return 1
    fi
    BENCH_RUNTIME_CLASSPATH="$build/classes:$(<"$build/runtime.classpath")"
    export BENCH_RUNTIME_CLASSPATH
    jq -n --arg version "$("$JAVA_HOME/bin/java" -version 2>&1)" \
        '{language:"java",version:$version,flags:$ARGS.positional,spool_directory:"per launch"}' \
        --args -- "${java_flags[@]}" > "$evidence/runtime-profile.json"
}

launch_adapter() {
    local -a command=("$JAVA_HOME/bin/java" "${java_flags[@]}" -Djava.io.tmpdir="$BENCH_SPOOL_DIR")
    if [[ -n ${BENCH_JACOCO_AGENT:-} ]]; then
        command+=("-javaagent:$BENCH_JACOCO_AGENT=destfile=$BENCH_CONTEXT/jacoco.exec,append=true,includes=bench.*")
    fi
    command+=(-cp "$BENCH_RUNTIME_CLASSPATH" bench.adapter.Main)
    if [[ -n ${BENCH_DOWNLOAD_TRACER:-} ]]; then
        trace_download_adapter "${command[@]}"
        return
    fi
    exec "${command[@]}"
}
