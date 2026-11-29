#!/usr/bin/env bash

prepare_gatling_runner() {
    local project=$1 build=$2 log=$3
    gatling_java="${PILOT_JAVA_HOME:-${JAVA_HOME:?Set JAVA_HOME to Linux Temurin 27.0.1.1+4}}/bin/java"
    "$gatling_java" -version 2> "$build/java-version.txt" || return
    grep -Fq '27.0.1.1+4' "$build/java-version.txt" || return
    JAVA_HOME="${gatling_java%/bin/java}" mvn -B -ntp -f "$project/pom.xml" \
        "-Dbench.build.directory=$build/gatling" "-Dmdep.outputFile=$build/gatling-classpath" \
        compile dependency:build-classpath > "$log" 2>&1 || return
    # The benchmark driver reads the classpath after calling this function.
    # shellcheck disable=SC2034
    gatling_classpath="$build/gatling/classes:$(<"$build/gatling-classpath")"
    tr ':' '\n' < "$build/gatling-classpath" | while IFS= read -r artifact || [[ -n $artifact ]]; do
        sha256sum -- "$artifact"
    done > "${log%/*}/gatling-runtime-artifacts.txt"
}
