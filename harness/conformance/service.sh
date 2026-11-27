source "${BENCH_DRIVER%/*}/harness/lifecycle.sh"

start_conformance_service() {
    if [[ ${BENCH_PREFLIGHT:-0} == 0 ]]; then
        bash "$BENCH_DRIVER" step "$1"
    fi
}

stop_conformance_service() {
    if [[ ${BENCH_PREFLIGHT:-0} == 0 ]]; then
        bash "$BENCH_DRIVER" step stop
    fi
}
