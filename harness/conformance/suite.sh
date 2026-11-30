#!/usr/bin/env bash

probe_fresh_routes() (
    local directory=$1 key="$BENCH_FIXTURE_DIR/signing-key" launch_key
    mkdir -p -- "$directory" || return
    cp -- "$key" "$directory/launch-key" || return
    trap 'mv -fT -- "$directory/launch-key" "$key" || exit 1' EXIT
    launch_key=$(od -An -v -tx1 "$key" | tr -d '[:space:]') || return
    openssl rand 16 > "$directory/replacement-key" || return
    mv -fT -- "$directory/replacement-key" "$key" || return
    phase startup-conformance || return
    BENCH_STARTUP_SIGNING_KEY_HEX="$launch_key" BENCH_COMPLETE_ROUTES_EVIDENCE="$directory/complete-routes" \
        run_spec_log "$directory/test.log" shared/complete_routes_spec.sh
)

check_shared_scenario() {
    local scenario=$1 log=$2
    BENCH_PREFLIGHT=0 run_spec_log "$log" "${scenario}_spec.sh" || return
    if [[ $scenario == download && -n ${BENCH_DOWNLOAD_TRACER:-} ]]; then
        verify_download_trace "$BENCH_CONTEXT" >> "$log" 2>&1
    fi
}

report_suite_check() {
    local adapter=$1 check=$2 result=$3 log=$4
    if (( result == 0 )); then
        printf 'PASS %s %s\n' "$adapter" "$check"
    else
        printf 'FAIL %s %s (%s)\n' "$adapter" "$check" "$log" >&2
        if [[ -f $log ]]; then cat -- "$log" >&2; fi
    fi
}

verify_conformance_suite() {
    local adapter=$1 evidence=$2 tracer=$3 started=$4 ci=$5
    local startup="$evidence/startup-conformance/test.log" logs="$evidence/checks"
    local check index result failed=0
    local -a concurrent=(health json download catalog webhook websocket) workers=()
    export BENCH_SHARED_SERVICE=1
    mkdir -p -- "$logs"
    if (( ! ci )); then configure_download_trace "$tracer"; fi
    prepare_download_challenge "$BENCH_CONTEXT" "$BENCH_FIXTURE_DIR/files"
    printf 'conformance\n' > "$evidence/verification-status"
    start_adapter health

    result=0
    probe_fresh_routes "$evidence/startup-conformance" || result=$?
    report_suite_check "$adapter" startup "$result" "$startup"
    if (( result )); then failed=1; fi

    for check in "${concurrent[@]}"; do
        check_shared_scenario "$check" "$logs/$check.log" &
        workers+=("$!")
    done
    for index in "${!concurrent[@]}"; do
        check=${concurrent[index]}
        result=0
        wait "${workers[index]}" || result=$?
        report_suite_check "$adapter" "$check" "$result" "$logs/$check.log"
        if (( result )); then failed=1; fi
    done

    # Upload changes shared storage and restarts the process. The download trace is complete.
    unset BENCH_DOWNLOAD_TRACER
    result=0
    check_shared_scenario upload "$logs/upload.log" || result=$?
    report_suite_check "$adapter" upload "$result" "$logs/upload.log"
    if (( result )); then
        failed=1
    else
        printf 'passed\n' > "$evidence/upload-status"
    fi

    if (( ! ci )) && ! run_spec_log "$BENCH_CONTEXT/complete-routes.log" shared/complete_routes_spec.sh; then
        printf 'Complete application check after upload failed.\n' >&2
        cat -- "$BENCH_CONTEXT/complete-routes.log" >&2
        failed=1
    fi
    stop_adapter
    if (( ! failed )); then printf 'passed\n' > "$evidence/verification-status"; fi
    printf 'Finished verification for %s in %ss\n' "$adapter" "$((SECONDS - started))"
    return "$failed"
}
