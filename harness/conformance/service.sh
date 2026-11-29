source "${BENCH_DRIVER%/*}/harness/lifecycle.sh"

start_conformance_service() {
    if [[ ${BENCH_PREFLIGHT:-0} == 0 ]]; then
        bash "$BENCH_DRIVER" step "$1"
    fi
}

stop_conformance_service() {
    if [[ ${BENCH_PREFLIGHT:-0} == 0 ]]; then
        local result=0
        if [[ ${BENCH_CHECK_COMPLETE_ROUTES:-0} == 1 ]]; then
            bash "${BENCH_DRIVER%/*}/harness/conformance/complete_routes.sh" || result=$?
        fi
        bash "$BENCH_DRIVER" step stop || return
        return "$result"
    fi
}
