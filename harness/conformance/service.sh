source "${BENCH_DRIVER%/*}/harness/lifecycle.sh"

start_conformance_service() {
    if [[ ${BENCH_PREFLIGHT:-0} == 0 && ${BENCH_SHARED_SERVICE:-0} == 0 ]]; then
        bash "$BENCH_DRIVER" step "$1"
    fi
}

stop_conformance_service() {
    if [[ ${BENCH_PREFLIGHT:-0} == 0 && ${BENCH_SHARED_SERVICE:-0} == 0 ]]; then
        local result=0
        if [[ ${BENCH_CHECK_COMPLETE_ROUTES:-0} == 1 ]]; then
            "${PILOT_SHELLSPEC:-shellspec}" --format documentation shared/complete_routes_spec.sh \
                > "$BENCH_CONTEXT/complete-routes.log" 2>&1 || result=$?
        fi
        bash "$BENCH_DRIVER" step stop || return
        return "$result"
    fi
}
